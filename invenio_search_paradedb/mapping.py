"""Translate OpenSearch mappings to a ParadeDB table layout.

Each index is stored in one table. The ``doc`` column holds the ``_source``;
the indexed values live in a few ``jsonb`` *projection* columns, one per
ParadeDB tokenizer:

* ``f_kw`` (``pdb.literal``) holds every exact-match or fast field:
  ``keyword``, numbers, dates, booleans and the bounds of range fields.
  ParadeDB infers the value type from JSON, so ranges, terms and sorting
  work on it.
* ``f_<tokenizer>_<hash>`` holds the ``text`` fields that share an analyzer.

A projection is a flat object keyed by the full OpenSearch field path, e.g.
``{"metadata.title.keyword": "...", "metadata.creators.person_or_org.name":
["Doe, A", "Smith, J"]}``. ParadeDB addresses these as
``f_kw.metadata.title.keyword``. Flat keys let a field and its multi-fields
(``x`` and ``x.keyword``) coexist.

PostgreSQL limits an index to 32 columns, so per-field expressions are not an
option: the RDM record mapping alone has more than 400 fields.

ParadeDB sorts a search's top hits from its index (a "Top K" scan) only on
columns, not on fields inside JSON. The fields listed in the index setting
``index.paradedb.sort_fields`` therefore also get a typed *sort column*
``s_<min|max>_<hash>`` holding the document's smallest or largest value, as
OpenSearch sorts multi-valued fields. ``-created`` (descending) needs the
largest value, ``created`` (ascending) the smallest.
"""

import enum
import fnmatch
import hashlib
import json
import math
import re
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from .analysis import LITERAL, STANDARD, Analysis, Tokenizer
from .exceptions import MapperParsingError, UnsupportedMappingError
from .templates import expand_dots

KW_COLUMN = "f_kw"
# PostgreSQL INDEX_MAX_KEYS (32) minus the key field and seq_no
MAX_COLUMNS = 30
SORT_FIELDS_SETTING = "sort_fields"  # index.paradedb.sort_fields
# index.paradedb.field_names: true (all text fields) or a list of text fields
# whose presence each document lists under FIELD_NAMES in f_kw, like
# OpenSearch's _field_names, so that exists queries on them run in ParadeDB
# (pg_search's exists needs a fast field, which text fields are not).
FIELD_NAMES_SETTING = "field_names"
FIELD_NAMES = "_field_names"
# Marks documents with an open (one-sided) range or several ranges in a range
# field, at <field>.irregular; their range bounds can't be counted as pairs.
RANGE_IRREGULAR = "irregular"


class Kind(enum.StrEnum):
    """How a field is indexed."""

    TEXT = "text"
    KEYWORD = "keyword"
    NUMBER = "number"
    DATE = "date"
    BOOLEAN = "boolean"
    RANGE = "range"
    PERCOLATOR = "percolator"
    IGNORED = "ignored"


_NUMBER_TYPES = {
    "long",
    "integer",
    "short",
    "byte",
    "double",
    "float",
    "half_float",
    "scaled_float",
    "unsigned_long",
}
_INT_TYPES = {"long", "integer", "short", "byte", "unsigned_long"}
_RANGE_TYPES = {
    "date_range",
    "integer_range",
    "long_range",
    "float_range",
    "double_range",
    "ip_range",
}
_KEYWORD_TYPES = {"keyword", "constant_keyword", "wildcard", "ip", "version"}
_UNSUPPORTED_TYPES = {"geo_point", "geo_shape", "knn_vector", "binary"}


@dataclass(frozen=True)
class FieldSpec:
    """One indexed OpenSearch field.

    :param path: Full field path, including multi-field suffixes.
    :param type: The OpenSearch type.
    :param kind: How the field is indexed.
    :param column: Projection column holding the values.
    :param tokenizer: Index-time tokenizer.
    :param search_tokenizer: Query-time tokenizer (``search_analyzer``).
    :param nested_path: Path of the closest ``nested`` ancestor, if any.
    :param ignore_above: Skip keyword values longer than this.
    :param date_format: OpenSearch ``format`` of date fields.
    :param source: Path of the ``_source`` value that feeds the field; differs
        from ``path`` for multi-fields.
    """

    path: str
    type: str
    kind: Kind
    column: str
    tokenizer: Tokenizer
    search_tokenizer: Tokenizer
    nested_path: str | None = None
    ignore_above: int | None = None
    date_format: str | None = None
    source: str = ""

    @property
    def index_field(self) -> str:
        """Field name in ParadeDB queries, e.g. ``f_kw.metadata.type``."""
        return f"{self.column}.{self.path}"


def column_for(tokenizer: Tokenizer) -> str:
    """Projection column that stores values indexed with ``tokenizer``."""
    return KW_COLUMN if tokenizer.is_literal else f"f_{tokenizer.slug}"


@dataclass
class _Node:
    """An object level of the mapping, used when projecting documents."""

    path: str
    dynamic: str
    nested_path: str | None
    children: dict[str, "_Child"] = field(default_factory=dict)


@dataclass
class _Child:
    """A mapped property: leaf field(s), an object, or both (copy_to only)."""

    specs: list[FieldSpec] = field(default_factory=list)
    node: _Node | None = None
    copy_to: list[str] = field(default_factory=list)
    enabled: bool = True
    flat: bool = False  # flat_object: index all leaves as keywords


_SORT_TYPES = {Kind.DATE: "timestamptz", Kind.NUMBER: "numeric", Kind.KEYWORD: "text"}


@dataclass(frozen=True)
class SortColumn:
    """A typed column with one sort value per document.

    :param field: The OpenSearch field path.
    :param mode: ``"min"`` (ascending sorts) or ``"max"`` (descending).
    :param sql_type: ``timestamptz``, ``numeric`` or ``text``.
    :param column: The column name.
    """

    field: str
    mode: str
    sql_type: str
    column: str

    @staticmethod
    def name(field: str, mode: str) -> str:
        """Column name for ``field`` and ``mode``."""
        digest = hashlib.sha1(field.encode()).hexdigest()[:10]
        return f"s_{mode}_{digest}"


@dataclass
class IndexLayout:
    """The ParadeDB layout of one OpenSearch index.

    Build it with :func:`translate`.
    """

    mappings: dict[str, Any]
    settings: dict[str, Any]
    fields: dict[str, FieldSpec]
    columns: dict[str, Tokenizer]
    root: _Node
    analysis: Analysis
    date_detection: bool = True
    numeric_detection: bool = False
    dynamic_templates: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    sort_columns: dict[str, SortColumn] = field(default_factory=dict)
    # text fields listed per document under FIELD_NAMES (see field_names)
    field_names: frozenset[str] = frozenset()

    def sort_column(self, path: str, mode: str) -> SortColumn | None:
        """The sort column of ``path`` for ``mode`` (``min``/``max``), if any."""
        return self.sort_columns.get(SortColumn.name(path, mode))

    def column_types(self) -> dict[str, str]:
        """SQL type of every column written per document, by name."""
        return {
            **{c: "jsonb" for c in self.columns},
            **{c: s.sql_type for c, s in self.sort_columns.items()},
        }

    def project(
        self, doc: dict[str, Any]
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        """Compute the projection columns for a document.

        :returns: ``(projections, new_mappings)``: projection values per
            column, and the mappings of new fields added through dynamic
            mapping, as a ``properties`` tree. Apply the latter with
            ``put_mapping`` semantics, and project the document again with the
            resulting layout, before storing it.

        The layout itself is not modified: new fields only become part of it
        once their mapping is stored.

        :raises MapperParsingError: for values that cannot be indexed, or new
            fields under ``dynamic: strict``.
        """
        out: dict[str, dict[str, list[Any]]] = {}
        new: dict[str, Any] = {}
        copies: list[tuple[str, Any]] = []
        # Dynamic fields are built on a scratch copy of the field registry.
        scratch = replace(
            self,
            fields=dict(self.fields),
            columns=dict(self.columns),
            warnings=list(self.warnings),
        )
        local: dict[tuple[int, str], _Child] = {}
        scratch._project_object(doc, self.root, out, new, copies, local)
        for target, value in copies:
            spec = scratch.fields.get(target)
            if spec is None:
                raise MapperParsingError(f"copy_to target [{target}] is not mapped")
            self._emit(spec, value, out)
        kw = out.setdefault(KW_COLUMN, {})
        if self.field_names:
            present = [
                path
                for path in sorted(self.field_names)
                if (spec := scratch.fields.get(path)) is not None
                and spec.path in out.get(spec.column, {})
            ]
            if present:
                kw[FIELD_NAMES] = present
        for spec in self.fields.values():
            if spec.kind is Kind.RANGE and any(
                len(kw.get(f"{spec.path}.{bound}", ())) > 1 for bound in ("gte", "lte")
            ):
                kw[f"{spec.path}.{RANGE_IRREGULAR}"] = [True]  # several ranges
        if not kw:
            del out[KW_COLUMN]  # as before: no keyword values, no column value
        projections: dict[str, Any] = {
            column: {k: v[0] if len(v) == 1 else v for k, v in values.items()}
            for column, values in out.items()
        }
        for name, sort in self.sort_columns.items():
            spec = self.fields[sort.field]
            values = out.get(spec.column, {}).get(spec.path)
            if values:
                projections[name] = _sort_value(spec, values, sort.mode)
        return projections, new

    def _project_object(
        self,
        obj: dict[str, Any],
        node: _Node,
        out: dict[str, dict[str, list[Any]]],
        new: dict[str, Any],
        copies: list[tuple[str, Any]],
        local: dict[tuple[int, str], _Child],
    ) -> None:
        for key, value in obj.items():
            path = f"{node.path}.{key}" if node.path else key
            child = node.children.get(key) or local.get((id(node), key))
            if child is None:
                child = self._dynamic(node, key, path, value, new)
                if child is None:
                    continue
                local[(id(node), key)] = child
            if not child.enabled:
                continue
            for item in _iter_values(value):
                if child.copy_to:
                    copies.extend((target, item) for target in child.copy_to)
                if child.flat:
                    for leaf_path, leaf in _flatten(item, path):
                        self._emit(child.specs[0], leaf, out, path=leaf_path)
                        self._emit(child.specs[0], leaf, out)
                elif isinstance(item, dict):
                    if child.node is not None:
                        self._project_object(item, child.node, out, new, copies, local)
                    elif child.specs and child.specs[0].kind in (
                        Kind.RANGE,
                        Kind.PERCOLATOR,
                    ):
                        for spec in child.specs:
                            self._emit(spec, item, out)
                    elif child.specs and child.specs[0].kind is not Kind.IGNORED:
                        raise MapperParsingError(
                            f"object value for non-object field [{path}]"
                        )
                else:
                    for spec in child.specs:
                        self._emit(spec, item, out)

    def _emit(
        self,
        spec: FieldSpec,
        value: Any,
        out: dict[str, dict[str, list[Any]]],
        path: str | None = None,
    ) -> None:
        if value is None or spec.kind is Kind.IGNORED:
            return
        key = path or spec.path
        if spec.kind is Kind.PERCOLATOR:
            out.setdefault(KW_COLUMN, {}).setdefault(key, []).append(True)
            return
        if spec.kind is Kind.RANGE:
            if not isinstance(value, dict):
                raise MapperParsingError(f"range field [{key}] needs an object")
            bounds: dict[str, Any] = {}
            for bound, ops in (("gte", ("gte", "gt")), ("lte", ("lte", "lt"))):
                raw = next((value[op] for op in ops if value.get(op) is not None), None)
                if raw is None:
                    continue
                if spec.type == "date_range":
                    bounds[bound] = normalize_date(raw, spec.date_format)
                elif spec.type == "ip_range":
                    bounds[bound] = str(raw)
                else:
                    bounds[bound] = normalize_number(
                        raw, spec.type.removesuffix("_range")
                    )
            if len(bounds) == 2 and spec.type != "ip_range":
                low, high = bounds["gte"], bounds["lte"]
                if spec.type == "date_range":
                    low, high = datetime.fromisoformat(low), datetime.fromisoformat(
                        high
                    )
                if low > high:
                    raise MapperParsingError(
                        f"min value ({bounds['gte']}) is greater than max value "
                        f"({bounds['lte']}) in range field [{key}]"
                    )
            kw = out.setdefault(KW_COLUMN, {})
            for bound, norm in bounds.items():
                kw.setdefault(f"{key}.{bound}", []).append(norm)
            if bounds and len(bounds) == 1:
                kw[f"{key}.{RANGE_IRREGULAR}"] = [True]  # open range
            return
        if isinstance(value, (dict, list)):
            raise MapperParsingError(f"cannot index {type(value).__name__} in [{key}]")
        match spec.kind:
            case Kind.TEXT:
                norm = value if isinstance(value, str) else _to_keyword(value)
            case Kind.KEYWORD:
                norm = value if isinstance(value, str) else _to_keyword(value)
                if spec.ignore_above is not None and len(norm) > spec.ignore_above:
                    return
            case Kind.NUMBER:
                norm = normalize_number(value, spec.type)
            case Kind.DATE:
                norm = normalize_date(value, spec.date_format)
            case Kind.BOOLEAN:
                norm = normalize_boolean(value)
        out.setdefault(spec.column, {}).setdefault(key, []).append(norm)

    # -- dynamic mapping ---------------------------------------------------

    def _dynamic(
        self, node: _Node, key: str, path: str, value: Any, new: dict[str, Any]
    ) -> _Child | None:
        """Map a new field like OpenSearch's dynamic mapping would."""
        if node.dynamic in ("false", "runtime"):
            return None
        if node.dynamic == "strict":
            raise MapperParsingError(
                f"mapping set to strict, dynamic introduction of [{key}] within "
                f"[{node.path or '_doc'}] is not allowed",
                error_type="strict_dynamic_mapping_exception",
            )
        sample = next(iter(_iter_values(value)), None)
        if sample is None:
            return None  # OpenSearch does not map null/empty values
        definition = self._dynamic_definition(key, path, sample)
        if definition is None:
            return None
        # Record the new mapping under its parent path.
        target = new
        for part in path.split(".")[:-1]:
            target = target.setdefault(part, {}).setdefault("properties", {})
        target[key] = deepcopy(definition)
        return _build_child(self, key, path, definition, node)

    def _dynamic_definition(
        self, key: str, path: str, sample: Any
    ) -> dict[str, Any] | None:
        match_type = _json_mapping_type(
            sample, self.date_detection, self.numeric_detection
        )
        for template in self.dynamic_templates:
            ((name, spec),) = template.items()
            if _template_matches(spec, key, path, match_type):
                mapping = deepcopy(spec["mapping"])
                default_type = _default_dynamic(match_type)["type"]
                return _substitute(mapping, key, default_type)
        return _default_dynamic(match_type)


def _iter_values(value: Any) -> Iterator[Any]:
    """Iterate a value, flattening (nested) arrays and skipping nulls."""
    if isinstance(value, list):
        for item in value:
            yield from _iter_values(item)
    elif value is not None:
        yield value


def _flatten(value: Any, prefix: str) -> Iterator[tuple[str, Any]]:
    """Yield ``(dotted path, leaf)`` pairs of a ``flat_object`` value."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _flatten(v, f"{prefix}.{k}")
    elif isinstance(value, list):
        for v in value:
            yield from _flatten(v, prefix)
    elif value is not None:
        yield prefix, value


def _to_keyword(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _json_mapping_type(sample: Any, date_detection: bool, numeric: bool) -> str:
    if isinstance(sample, bool):
        return "boolean"
    if isinstance(sample, int):
        return "long"
    if isinstance(sample, float):
        return "double"
    if isinstance(sample, dict):
        return "object"
    if isinstance(sample, str):
        if date_detection and _looks_like_date(sample):
            return "date"
        if numeric:
            try:
                float(sample)
            except ValueError:
                pass
            else:
                return "long" if re.fullmatch(r"-?\d+", sample) else "double"
    return "string"


def _looks_like_date(value: str) -> bool:
    """OpenSearch's default ``dynamic_date_formats`` (approximation)."""
    if not re.fullmatch(r"\d{4}[-/]\d{2}[-/]\d{2}([T ][\d:.]+(Z|[+-][\d:]+)?)?", value):
        return False
    try:
        normalize_date(value.replace("/", "-"), None)
    except MapperParsingError:
        return False
    return True


def _default_dynamic(match_type: str) -> dict[str, Any]:
    match match_type:
        case "string":
            return {
                "type": "text",
                "fields": {"keyword": {"type": "keyword", "ignore_above": 256}},
            }
        case "long":
            return {"type": "long"}
        case "double":
            return {"type": "float"}
        case "object":
            return {"type": "object"}
        case _:
            return {"type": match_type}


def _template_matches(spec: dict[str, Any], key: str, path: str, mtype: str) -> bool:
    expected = spec.get("match_mapping_type")
    if expected not in (None, "*", mtype):
        return False

    def matches(pattern: str | list[str], value: str) -> bool:
        patterns = [pattern] if isinstance(pattern, str) else pattern
        if spec.get("match_pattern") == "regex":
            return any(re.fullmatch(p, value) for p in patterns)
        return any(fnmatch.fnmatchcase(value, p) for p in patterns)

    if "match" in spec and not matches(spec["match"], key):
        return False
    if "unmatch" in spec and matches(spec["unmatch"], key):
        return False
    if "path_match" in spec and not matches(spec["path_match"], path):
        return False
    if "path_unmatch" in spec and matches(spec["path_unmatch"], path):
        return False
    return True


def _substitute(mapping: Any, name: str, dynamic_type: str) -> Any:
    if isinstance(mapping, dict):
        return {k: _substitute(v, name, dynamic_type) for k, v in mapping.items()}
    if isinstance(mapping, list):
        return [_substitute(v, name, dynamic_type) for v in mapping]
    if isinstance(mapping, str):
        return mapping.replace("{name}", name).replace("{dynamic_type}", dynamic_type)
    return mapping


# -- value normalisation ---------------------------------------------------


def normalize_number(value: Any, os_type: str) -> int | float:
    """Coerce a number like OpenSearch does (``coerce: true``)."""
    if isinstance(value, bool):
        raise MapperParsingError(f"cannot parse boolean {value} as {os_type}")
    try:
        number = float(value) if isinstance(value, str) else value
    except ValueError as exc:
        raise MapperParsingError(f"cannot parse {value!r} as {os_type}") from exc
    if not isinstance(number, (int, float)) or (
        isinstance(number, float) and not math.isfinite(number)
    ):
        raise MapperParsingError(f"cannot parse {value!r} as {os_type}")
    if os_type in _INT_TYPES:
        return int(number)
    return number


def normalize_boolean(value: Any) -> bool:
    """Accept ``true``/``false`` and their string forms (and ``""``)."""
    if isinstance(value, bool):
        return value
    if value in ("true",):
        return True
    if value in ("false", ""):
        return False
    raise MapperParsingError(f"cannot parse {value!r} as boolean")


_YEAR = re.compile(r"^(\d{4})$")
_YEAR_MONTH = re.compile(r"^(\d{4})-(\d{2})$")


def strftime(moment: datetime, pattern: str) -> str:
    """``moment.strftime(pattern)`` with four-digit years on every platform.

    glibc writes years before 1000 without leading zeros (``900``), which
    neither ``datetime.fromisoformat`` (before Python 3.12) nor OpenSearch
    formats expect.
    """
    return moment.strftime(pattern.replace("%Y", f"{moment.year:04d}"))


def normalize_date(value: Any, date_format: str | None) -> str:
    """Return an RFC 3339 UTC timestamp, which ParadeDB indexes as a date.

    Supports OpenSearch's default ``strict_date_optional_time||epoch_millis``
    and ``epoch_second``. Values without a time zone are UTC.
    """
    formats = (date_format or "strict_date_optional_time||epoch_millis").split("||")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value if "epoch_second" in formats else value / 1000
        moment = datetime.fromtimestamp(seconds, UTC)
    elif isinstance(value, str):
        text = value.strip()
        if m := _YEAR.match(text):
            moment = datetime(int(m[1]), 1, 1, tzinfo=UTC)
        elif m := _YEAR_MONTH.match(text):
            try:
                moment = datetime(int(m[1]), int(m[2]), 1, tzinfo=UTC)
            except ValueError as exc:
                raise MapperParsingError(f"failed to parse date {value!r}") from exc
        elif re.fullmatch(r"-?\d+", text) and any(
            f.startswith("epoch") for f in formats
        ):
            return normalize_date(int(text), date_format)
        else:
            try:
                moment = datetime.fromisoformat(text.replace(" ", "T", 1))
            except ValueError as exc:
                raise MapperParsingError(f"failed to parse date {value!r}") from exc
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=UTC)
    else:
        raise MapperParsingError(f"failed to parse date {value!r}")
    moment = moment.astimezone(UTC)
    if moment.microsecond:
        return strftime(moment, "%Y-%m-%dT%H:%M:%S.%fZ")
    return strftime(moment, "%Y-%m-%dT%H:%M:%SZ")


# -- translation -----------------------------------------------------------


def translate(body: dict[str, Any]) -> IndexLayout:
    """Translate an OpenSearch index body (``mappings`` and ``settings``).

    :raises UnsupportedMappingError: if the layout needs more columns than a
        PostgreSQL index can hold.
    """
    mappings = body.get("mappings") or {}
    settings = body.get("settings") or {}
    analysis = Analysis(settings)
    root = _Node(
        path="", dynamic=str(mappings.get("dynamic", "true")).lower(), nested_path=None
    )
    layout = IndexLayout(
        mappings=mappings,
        settings=settings,
        fields={},
        columns={KW_COLUMN: LITERAL, column_for(STANDARD): STANDARD},
        root=root,
        analysis=analysis,
        date_detection=mappings.get("date_detection", True),
        numeric_detection=mappings.get("numeric_detection", False),
        dynamic_templates=mappings.get("dynamic_templates", []),
    )
    mappings = {**mappings, "properties": expand_dots(mappings.get("properties") or {})}
    layout.mappings = mappings
    for name, definition in mappings["properties"].items():
        root.children[name] = _build_child(layout, name, name, definition, root)

    # Dynamic templates may introduce analyzers at write time; create their
    # columns up front so that new fields never need DDL.
    for template in layout.dynamic_templates:
        ((name, spec),) = template.items()
        probe = _substitute(spec.get("mapping", {}), "probe", "string")
        _register_tokenizers(layout, probe)

    layout.warnings = list(dict.fromkeys(layout.warnings + analysis.warnings))
    if len(layout.columns) > MAX_COLUMNS:
        raise UnsupportedMappingError(
            f"mapping needs {len(layout.columns)} analyzer columns; at most "
            f"{MAX_COLUMNS} are supported"
        )
    _add_sort_columns(layout, sort_fields(settings))
    layout.field_names = _text_fields(layout, field_names(settings))
    return layout


def field_names(settings: dict[str, Any]) -> bool | list[str]:
    """``index.paradedb.field_names`` of normalised settings."""
    value = (settings.get("index") or {}).get("paradedb", {}).get(FIELD_NAMES_SETTING)
    if isinstance(value, str):
        if value.strip().lower() in ("true", "false", ""):
            return value.strip().lower() == "true"
        return [v.strip() for v in value.split(",") if v.strip()]
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return bool(value)


def _text_fields(layout: IndexLayout, chosen: bool | list[str]) -> frozenset[str]:
    """The text fields (outside nested objects) ``chosen`` covers."""
    if not chosen:
        return frozenset()
    text_fields = {
        path
        for path, spec in layout.fields.items()
        if spec.kind is Kind.TEXT and not spec.nested_path
    }
    if chosen is True:
        return frozenset(text_fields)
    return frozenset(p for p in chosen if p in text_fields)


def sort_fields(settings: dict[str, Any]) -> list[str]:
    """``index.paradedb.sort_fields`` of normalised settings."""
    value = (settings.get("index") or {}).get("paradedb", {}).get(SORT_FIELDS_SETTING)
    if isinstance(value, str):
        value = [v.strip() for v in value.split(",") if v.strip()]
    return [str(v) for v in value or []]


def _add_sort_columns(layout: IndexLayout, signed: list[str]) -> None:
    """Sort columns for the mapped date, number and keyword fields.

    Fields inside ``nested`` objects are skipped (OpenSearch sorts them with
    a ``nested`` clause), and so are fields beyond the column limit.
    """
    for entry in signed:
        path = entry.lstrip("+-")
        mode = "max" if entry.startswith("-") else "min"
        spec = layout.fields.get(path)
        if spec is None or spec.nested_path or spec.kind not in _SORT_TYPES:
            continue
        name = SortColumn.name(path, mode)
        if name in layout.sort_columns:
            continue
        if len(layout.columns) + len(layout.sort_columns) >= MAX_COLUMNS:
            layout.warnings.append(f"no sort column for [{entry}]: column limit")
            continue
        layout.sort_columns[name] = SortColumn(path, mode, _SORT_TYPES[spec.kind], name)


def column_value(sql_type: str, value: Any) -> Any:
    """A projection (``jsonb``) or sort column value as a bind parameter."""
    if sql_type == "jsonb":
        return json.dumps(value) if value else None
    return value


def _sort_value(spec: FieldSpec, values: list[Any], mode: str) -> Any:
    """The smallest or largest of a field's projected values."""
    pick = max if mode == "max" else min
    if spec.kind is Kind.DATE:
        return pick(values, key=lambda v: datetime.fromisoformat(v))
    return pick(values)


def _register_tokenizers(layout: IndexLayout, definition: dict[str, Any]) -> None:
    """Add the columns that a (template) field definition would need."""
    ftype = definition.get("type", "object" if "properties" in definition else None)
    if ftype in ("text", "match_only_text", "search_as_you_type", "completion"):
        tok = layout.analysis.analyzer(definition.get("analyzer"))
        layout.columns.setdefault(column_for(tok), tok)
    for sub in definition.get("fields", {}).values():
        _register_tokenizers(layout, sub)
    for sub in definition.get("properties", {}).values():
        _register_tokenizers(layout, sub)


def _leaf_specs(
    layout: IndexLayout,
    path: str,
    definition: dict[str, Any],
    nested: str | None,
    source: str | None = None,
) -> list[FieldSpec]:
    """Field specs for a leaf field and its multi-fields."""
    source = source or path
    ftype = definition["type"]
    analysis = layout.analysis
    specs: list[FieldSpec] = []

    def add(
        kind: Kind,
        tok: Tokenizer = LITERAL,
        search: Tokenizer | None = None,
        sub_path: str = path,
        **extra: Any,
    ) -> FieldSpec:
        column = column_for(tok)
        layout.columns.setdefault(column, tok)
        spec = FieldSpec(
            path=sub_path,
            type=ftype,
            kind=kind,
            column=column,
            tokenizer=tok,
            search_tokenizer=search or tok,
            nested_path=nested,
            source=source,
            **extra,
        )
        layout.fields[sub_path] = spec
        specs.append(spec)
        return spec

    if ftype in ("text", "match_only_text"):
        if definition.get("index") is False:
            add(Kind.IGNORED)
        else:
            tok = analysis.analyzer(definition.get("analyzer"))
            search_name = definition.get("search_analyzer")
            search = analysis.analyzer(search_name) if search_name else tok
            add(Kind.TEXT, tok, search)
    elif ftype in ("search_as_you_type", "completion"):
        tok = analysis.analyzer(definition.get("analyzer"))
        add(Kind.TEXT, tok)
        if ftype == "search_as_you_type":
            # OpenSearch's synthetic sub-fields receive the same value.
            # Shingles (_2gram, _3gram) are approximated by the main analyzer.
            prefix = Tokenizer.build("edge_ngram", 1, 20, lowercase=True)
            add(Kind.TEXT, prefix, tok, sub_path=f"{path}._index_prefix")
            add(Kind.TEXT, tok, sub_path=f"{path}._2gram")
            add(Kind.TEXT, tok, sub_path=f"{path}._3gram")
    elif ftype in _KEYWORD_TYPES or ftype in ("flat_object", "join"):
        add(
            Kind.KEYWORD,
            analysis.normalizer(definition.get("normalizer")),
            ignore_above=definition.get("ignore_above"),
        )
    elif ftype in _NUMBER_TYPES:
        add(Kind.NUMBER)
    elif ftype in ("date", "date_nanos"):
        add(Kind.DATE, date_format=definition.get("format"))
    elif ftype == "boolean":
        add(Kind.BOOLEAN)
    elif ftype in _RANGE_TYPES:
        add(Kind.RANGE, date_format=definition.get("format"))
    elif ftype == "percolator":
        # The stored query lives in _source; a marker makes it findable.
        add(Kind.PERCOLATOR)
    elif ftype in _UNSUPPORTED_TYPES or ftype == "alias":
        layout.warnings.append(f"{path}: type {ftype!r} is not indexed")
        add(Kind.IGNORED)
    else:
        layout.warnings.append(f"{path}: unknown type {ftype!r} is not indexed")
        add(Kind.IGNORED)

    for sub_name, sub_def in (definition.get("fields") or {}).items():
        sub_path = f"{path}.{sub_name}"
        specs.extend(_leaf_specs(layout, sub_path, sub_def, nested, source))
    return specs


def _build_child(
    layout: IndexLayout, name: str, path: str, definition: dict[str, Any], parent: _Node
) -> _Child:
    ftype = definition.get("type")
    if ftype is None and "properties" not in definition and "dynamic" not in definition:
        ftype = "object"
    child = _Child(copy_to=_as_list(definition.get("copy_to")))
    if ftype in (None, "object", "nested"):
        child.enabled = definition.get("enabled", True) is not False
        nested = path if ftype == "nested" else parent.nested_path
        node = _Node(
            path=path,
            dynamic=str(definition.get("dynamic", parent.dynamic)).lower(),
            nested_path=nested,
        )
        for sub_name, sub_def in (definition.get("properties") or {}).items():
            node.children[sub_name] = _build_child(
                layout, sub_name, f"{path}.{sub_name}", sub_def, node
            )
        child.node = node
        return child

    child.specs = _leaf_specs(layout, path, definition, parent.nested_path)
    if ftype == "flat_object":
        child.flat = True
    if ftype == "join":
        # {"name": "...", "parent": "..."} or just the relation name
        node = _Node(path=path, dynamic="false", nested_path=parent.nested_path)
        for sub in ("name", "parent"):
            spec = FieldSpec(
                path=f"{path}.{sub}",
                type="keyword",
                kind=Kind.KEYWORD,
                column=KW_COLUMN,
                tokenizer=LITERAL,
                search_tokenizer=LITERAL,
                nested_path=parent.nested_path,
                source=path,
            )
            layout.fields[spec.path] = spec
            node.children[sub] = _Child(specs=[spec])
        child.node = node
    return child


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    return [value] if isinstance(value, str) else list(value)
