"""Index settings, mapping merges and index templates.

Pure functions: they take and return plain dicts and never touch the database.
"""

import fnmatch
from copy import deepcopy
from typing import Any

from .exceptions import MappingConflictError

_OBJECT_TYPES = {None, "object", "nested"}

# Leaf parameters that put_mapping may change on an existing field.
_UPDATABLE_PARAMS = {"fields", "ignore_above", "copy_to", "meta"}


def normalize_settings(settings: dict[str, Any] | None) -> dict[str, Any]:
    """Normalise settings to ``{"index": {...}}`` with nested keys.

    OpenSearch accepts ``{"number_of_shards": 1}``,
    ``{"index": {"number_of_shards": 1}}`` and
    ``{"index.number_of_shards": 1}``; all three normalise to the second form.
    """
    flat: dict[str, Any] = {}

    def flatten(prefix: str, value: Any) -> None:
        if isinstance(value, dict) and (value or not prefix):
            for k, v in value.items():
                flatten(f"{prefix}.{k}" if prefix else k, v)
        else:
            flat[prefix] = value

    flatten("", settings or {})
    nested: dict[str, Any] = {}
    for key, value in flat.items():
        parts = key.split(".")
        if parts[0] != "index":
            parts.insert(0, "index")
        target = nested
        for part in parts[:-1]:
            target = target.setdefault(part, {})
        target[parts[-1]] = value
    nested.setdefault("index", {})
    return nested


def merge_settings(base: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    """Merge normalised settings; values in ``update`` win."""
    return _deep_merge(base, update)


def _deep_merge(base: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    result = deepcopy(base)
    for key, value in update.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def merge_mappings(
    base: dict[str, Any], update: dict[str, Any], strict: bool = True
) -> dict[str, Any]:
    """Merge ``update`` into ``base`` mappings.

    :param strict: ``put_mapping`` semantics: new fields and multi-fields may
        be added, but an existing field's type or analysis may not change.
        Without ``strict`` (template composition), ``update`` overrides.
    :raises MappingConflictError: on a forbidden change in strict mode.
    """
    result = deepcopy(base)
    for key, value in update.items():
        if key == "properties":
            result["properties"] = _merge_properties(
                result.get("properties", {}), expand_dots(value), strict, prefix=""
            )
        else:
            result[key] = deepcopy(value)
    return result


def expand_dots(properties: dict[str, Any]) -> dict[str, Any]:
    """Expand dotted field names into objects, like OpenSearch.

    ``{"custom_fields.color": {...}}`` (as invenio-records-resources' custom
    fields send it) becomes ``{"custom_fields": {"properties": {"color": ...}}}``.
    """
    result: dict[str, Any] = {}
    for name, definition in properties.items():
        if isinstance(definition, dict) and "properties" in definition:
            definition = {
                **definition,
                "properties": expand_dots(definition["properties"]),
            }
        head, dot, rest = name.partition(".")
        if not dot:
            if head in result and "properties" in result[head]:
                merged = {**result[head], **definition}
                merged["properties"] = {
                    **result[head]["properties"],
                    **definition.get("properties", {}),
                }
                result[head] = merged
            else:
                result[head] = definition
            continue
        nested = expand_dots({rest: definition})
        parent = result.setdefault(head, {})
        parent.setdefault("properties", {}).update(nested)
    return result


def _field_type(definition: dict[str, Any]) -> str | None:
    if "type" in definition:
        return definition["type"]
    return None if "properties" in definition or not definition else "object"


def _merge_properties(
    base: dict[str, Any], update: dict[str, Any], strict: bool, prefix: str
) -> dict[str, Any]:
    result = deepcopy(base)
    for name, new in update.items():
        path = f"{prefix}{name}"
        old = result.get(name)
        if old is None:
            result[name] = deepcopy(new)
            continue
        old_type, new_type = _field_type(old), _field_type(new)
        if old_type in _OBJECT_TYPES and new_type in _OBJECT_TYPES:
            if strict and (old_type or "object") != (new_type or "object"):
                raise MappingConflictError(
                    f"can't merge a non object mapping [{path}] with an object mapping"
                    if new_type == "nested" or old_type == "nested"
                    else f"mapper [{path}] cannot be changed"
                )
            merged = {
                **deepcopy(old),
                **{k: v for k, v in new.items() if k != "properties"},
            }
            merged["properties"] = _merge_properties(
                old.get("properties", {}), new.get("properties", {}), strict, f"{path}."
            )
            if not merged["properties"]:
                merged.pop("properties")
            result[name] = merged
            continue
        if not strict:
            merged = {**deepcopy(old), **deepcopy(new)}
            if "fields" in old and "fields" in new:
                merged["fields"] = _merge_properties(
                    old["fields"], new["fields"], strict, f"{path}."
                )
            result[name] = merged
            continue
        if old_type != new_type:
            raise MappingConflictError(
                f"mapper [{path}] cannot be changed from type [{old_type}] "
                f"to [{new_type}]"
            )
        for param in set(old) | set(new):
            if param in _UPDATABLE_PARAMS or param == "type":
                continue
            if param in new and old.get(param) != new.get(param):
                raise MappingConflictError(
                    f"Mapper for [{path}] conflicts with existing mapper: "
                    f"Cannot update parameter [{param}] from [{old.get(param)}] "
                    f"to [{new.get(param)}]"
                )
        merged = deepcopy(old)
        for param in _UPDATABLE_PARAMS - {"fields"}:
            if param in new:
                merged[param] = deepcopy(new[param])
        if "fields" in new:
            merged["fields"] = _merge_properties(
                old.get("fields", {}), new["fields"], strict, f"{path}."
            )
        result[name] = merged
    return result


def _patterns(body: dict[str, Any]) -> list[str]:
    patterns = body.get("index_patterns", [])
    return [patterns] if isinstance(patterns, str) else list(patterns)


def matches(name: str, body: dict[str, Any]) -> bool:
    """Whether an index name matches a template's ``index_patterns``."""
    return any(fnmatch.fnmatchcase(name, p) for p in _patterns(body))


def resolve_templates(
    name: str,
    legacy: dict[str, dict[str, Any]],
    composable: dict[str, dict[str, Any]],
    components: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """Combine the templates that apply to a new index.

    As in OpenSearch, the highest-priority matching composable template wins
    (with its component templates applied first). Legacy templates apply only
    if no composable template matches; all matching ones are merged in
    ascending ``order``.

    :returns: ``(settings, mappings, aliases, data_stream)``.
    """
    settings: dict[str, Any] = {"index": {}}
    mappings: dict[str, Any] = {}
    aliases: dict[str, Any] = {}

    def apply(template: dict[str, Any]) -> None:
        nonlocal settings, mappings
        settings = merge_settings(
            settings, normalize_settings(template.get("settings"))
        )
        mappings = merge_mappings(
            mappings, template.get("mappings") or {}, strict=False
        )
        aliases.update(deepcopy(template.get("aliases") or {}))

    candidates = [
        (body.get("priority", 0), tname, body)
        for tname, body in composable.items()
        if matches(name, body)
    ]
    if candidates:
        _, _, chosen = max(candidates, key=lambda c: (c[0], c[1]))
        for component in chosen.get("composed_of", []):
            if component in components:
                apply(components[component].get("template", {}))
        apply(chosen.get("template", {}))
        return settings, mappings, aliases, chosen.get("data_stream")

    for _, _, body in sorted(
        (body.get("order", 0), tname, body)
        for tname, body in legacy.items()
        if matches(name, body)
    ):
        apply(body)
    return settings, mappings, aliases, None


def find_field(
    mappings: dict[str, Any], path: str
) -> tuple[str, dict[str, Any]] | None:
    """Find a field definition by dotted path, including multi-fields.

    :returns: ``(leaf name, definition)`` or ``None``.
    """
    props = mappings.get("properties", {})
    parts = path.split(".")
    definition: dict[str, Any] | None = None
    for i, part in enumerate(parts):
        if part in props:
            definition = props[part]
        elif definition is not None and part in definition.get("fields", {}):
            definition = definition["fields"][part]
        else:
            return None
        props = definition.get("properties", {})
        if i == len(parts) - 1:
            return part, definition
    return None


def field_paths(mappings: dict[str, Any]) -> list[str]:
    """All field paths (objects, leaves and multi-fields) of a mapping."""
    paths: list[str] = []

    def walk(props: dict[str, Any], prefix: str) -> None:
        for name, definition in props.items():
            path = f"{prefix}{name}"
            paths.append(path)
            for sub in definition.get("fields", {}):
                paths.append(f"{path}.{sub}")
            walk(definition.get("properties", {}), f"{path}.")

    walk(mappings.get("properties", {}), "")
    return paths
