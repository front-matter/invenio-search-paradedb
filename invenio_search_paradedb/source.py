"""``_source`` filtering (``_source``, ``_source_includes``, ``_source_excludes``)."""

from fnmatch import fnmatchcase
from typing import Any

Patterns = list[str] | None


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return [str(v) for v in value]


def source_params(params: dict[str, Any]) -> tuple[Patterns | bool, Patterns]:
    """Read the source filter from request parameters or a search body.

    :returns: ``(includes, excludes)``; ``includes`` is ``False`` when the
        source is not wanted, ``None`` (or empty) for all fields.
    """
    source = params.get("_source")
    includes: Patterns | bool = None
    excludes: Patterns = None
    if source is False or (isinstance(source, str) and source.lower() == "false"):
        return False, None
    if isinstance(source, dict):
        includes = _as_list(source.get("includes", source.get("include")))
        excludes = _as_list(source.get("excludes", source.get("exclude")))
    elif isinstance(source, (str, list)) and not (
        isinstance(source, str) and source.lower() == "true"
    ):
        includes = _as_list(source)
    extra_inc = _as_list(params.get("_source_includes", params.get("_source_include")))
    extra_exc = _as_list(params.get("_source_excludes", params.get("_source_exclude")))
    if extra_inc:
        includes = (includes or []) + extra_inc  # type: ignore[operator]
    if extra_exc:
        excludes = (excludes or []) + extra_exc
    return includes, excludes


def _matches(path: str, pattern: str) -> bool:
    return (
        fnmatchcase(path, pattern)
        or path.startswith(pattern + ".")
        or fnmatchcase(path, pattern + ".*")
    )


def _may_contain(path: str, pattern: str) -> bool:
    """Whether fields below ``path`` could match ``pattern``."""
    return pattern.startswith(path + ".") or "*" in pattern


def _filter(value: Any, prefix: str, includes: list[str], excludes: list[str]) -> Any:
    if isinstance(value, list):
        items = [_filter(v, prefix, includes, excludes) for v in value]
        if includes:
            # objects with no included field disappear, like in OpenSearch
            items = [
                i
                for i, original in zip(items, value, strict=True)
                if not (isinstance(original, dict) and i == {})
            ]
        return items
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {}
    for key, child in value.items():
        path = f"{prefix}{key}"
        if any(_matches(path, p) for p in excludes):
            continue
        if not includes or any(_matches(path, p) for p in includes):
            out[key] = _filter(child, f"{path}.", [], excludes) if excludes else child
        elif isinstance(child, (dict, list)) and any(
            _may_contain(path, p) for p in includes
        ):
            sub = _filter(child, f"{path}.", includes, excludes)
            if sub not in ({}, []):
                out[key] = sub
    return out


def filter_source(
    doc: dict[str, Any], includes: Patterns | bool, excludes: Patterns
) -> dict[str, Any] | None:
    """Apply a source filter; ``None`` if no source is wanted."""
    if includes is False:
        return None
    if not includes and not excludes:
        return doc
    return _filter(doc, "", list(includes or []), list(excludes or []))
