"""Document APIs: ``index``, ``create``, ``update``, ``delete``, ``bulk``, ``get``.

Semantics follow OpenSearch where Invenio relies on them:

* ``version_type=external``/``external_gte`` (invenio-indexer's default):
  a write with a lower (or, for ``external``, equal) version than the stored
  one fails with ``409 version_conflict_engine_exception``.
* ``op_type=create`` fails with 409 if the document exists.
* ``if_seq_no``/``if_primary_term`` optimistic concurrency.
* Writing to a missing index creates it, applying matching templates
  (invenio-stats' monthly event indices, audit-log data streams).
* Writing through an alias targets its write index.
* New fields are added to the mapping (dynamic mapping) in the same
  transaction, before the document is stored.
* In ``bulk``, every item succeeds or fails on its own; ``errors`` is set if
  any item failed.

Writes to one index are batched: the affected rows are locked in id order
(``SELECT … FOR UPDATE``), all actions are decided in request order, and the
final state of each document is written with one statement.
"""

import base64
import json
import time
import uuid
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from opensearchpy.exceptions import NotFoundError, TransportError
from sqlalchemy import text
from sqlalchemy.engine import Connection

from ._logging import get_logger
from .catalog import IndexRecord
from .ddl import quote_ident, seq_name
from .exceptions import MapperParsingError
from .indices import validate_index_name
from .mapping import column_value
from .responses import api, jsonable, search_error
from .source import filter_source, source_params
from .templates import merge_mappings

if TYPE_CHECKING:
    from .client import ParadeDBClient

log = get_logger()

PRIMARY_TERM = 1
_EXTERNAL = {"external", "external_gt", "external_gte"}


def generate_id() -> str:
    """A 20-character URL-safe id, like OpenSearch's auto-generated ids."""
    return base64.urlsafe_b64encode(uuid.uuid4().bytes)[:20].decode()


@dataclass
class Action:
    """One write action of a bulk request."""

    op: str  # index, create, update, delete
    index: str | None
    id: str | None
    source: dict[str, Any] | None = None
    version: int | None = None
    version_type: str | None = None
    if_seq_no: int | None = None
    if_primary_term: int | None = None
    position: int = 0


@dataclass
class _State:
    exists: bool
    version: int = 0
    seq_no: int = -1
    doc: dict[str, Any] | None = None
    dirty: bool = False


@dataclass
class _Outcome:
    status: int
    body: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


def _deep_merge(base: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    result = deepcopy(base)
    for key, value in update.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def parse_bulk(body: Any, index: str | None) -> list[Action]:
    """Parse a bulk body (NDJSON string/bytes or a list of lines/dicts)."""
    if isinstance(body, bytes):
        body = body.decode()
    if isinstance(body, str):
        lines: list[Any] = [line for line in body.splitlines() if line.strip()]
    else:
        lines = list(body)
    items = [
        json.loads(line) if isinstance(line, (str, bytes)) else jsonable(line)
        for line in lines
    ]
    actions: list[Action] = []
    pos = 0
    while pos < len(items):
        header = items[pos]
        if not isinstance(header, dict) or len(header) != 1:
            raise search_error(
                400, "illegal_argument_exception", "Malformed action/metadata line"
            )
        ((op, meta),) = header.items()
        if op not in ("index", "create", "update", "delete"):
            raise search_error(
                400, "illegal_argument_exception", f"Unknown action [{op}]"
            )
        meta = meta or {}

        source = None
        if op != "delete":
            pos += 1
            if pos >= len(items):
                raise search_error(
                    400, "illegal_argument_exception", "missing source line"
                )
            source = items[pos]
        actions.append(
            Action(
                op=op,
                index=meta.get("_index", index),
                id=None if meta.get("_id") is None else str(meta["_id"]),
                source=source,
                version=_meta(meta, "version"),
                version_type=_meta(meta, "version_type"),
                if_seq_no=meta.get("if_seq_no"),
                if_primary_term=meta.get("if_primary_term"),
                position=len(actions),
            )
        )
        pos += 1
    return actions


class Documents:
    """Write and read documents of ParadeDB-backed indices."""

    def __init__(self, client: "ParadeDBClient") -> None:
        """Bind to the parent client."""
        self.client = client
        self.catalog = client.catalog

    # -- target resolution ---------------------------------------------------

    def write_index(self, conn: Connection, name: str) -> IndexRecord:
        """The concrete index a write to ``name`` goes to (auto-created)."""
        record = self.catalog.get_index(conn, name)
        if record is not None:
            return record
        members = [a for a in self.catalog.aliases(conn) if a.alias == name]
        if members:
            if len(members) == 1:
                target = members[0].index_name
            else:
                writers = [a.index_name for a in members if a.is_write_index]
                if not writers:
                    raise search_error(
                        400,
                        "illegal_argument_exception",
                        f"no write index is defined for alias [{name}]. The write "
                        "index may be explicitly disabled using is_write_index=false "
                        "or the alias points to multiple indices without one being "
                        "designated as a write index",
                    )
                target = writers[0]
            record = self.catalog.get_index(conn, target)
            assert record is not None
            return record
        validate_index_name(name)
        try:
            return self.client.indices._create(conn, name, {})
        except TransportError as exc:
            if exc.error != "resource_already_exists_exception":
                raise
            record = self.catalog.get_index(conn, name)
            assert record is not None
            return record

    def read_index(self, conn: Connection, name: str) -> IndexRecord:
        """The single concrete index behind ``name`` for reads by id."""
        names = self.catalog.resolve(conn, name)
        if len(names) != 1:
            raise search_error(
                400,
                "illegal_argument_exception",
                f"alias [{name}] has more than one index associated with it "
                f"[{', '.join(names)}], can't execute a single index op",
            )
        record = self.catalog.get_index(conn, names[0])
        assert record is not None
        return record

    # -- writes ------------------------------------------------------------

    def execute(self, actions: list[Action]) -> list[tuple[str, _Outcome]]:
        """Run write actions in one transaction; return per-item outcomes."""
        outcomes: dict[int, tuple[str, _Outcome]] = {}
        with self.catalog.begin() as conn:
            groups: dict[str, list[Action]] = {}
            records: dict[str, IndexRecord] = {}
            for action in actions:
                if not action.index:
                    outcomes[action.position] = (
                        action.op,
                        _conflict_error(
                            "index is missing",
                            400,
                            "action_request_validation_exception",
                        ),
                    )
                    continue
                try:
                    record = records.get(action.index) or self.write_index(
                        conn, action.index
                    )
                except TransportError as exc:
                    error = (
                        exc.info["error"] if isinstance(exc.info, dict) else str(exc)
                    )
                    outcomes[action.position] = (
                        action.op,
                        _Outcome(
                            exc.status_code,
                            {"_index": action.index, "_id": action.id, "error": error},
                        ),
                    )
                    continue
                records[action.index] = record
                groups.setdefault(record.name, []).append(action)
            for name, group in groups.items():
                record = self.catalog.get_index(conn, name)
                assert record is not None
                for position, outcome in self._execute_index(conn, record, group):
                    outcomes[position] = outcome
        return [outcomes[i] for i in range(len(actions))]

    def _execute_index(
        self, conn: Connection, record: IndexRecord, actions: list[Action]
    ) -> list[tuple[int, tuple[str, _Outcome]]]:
        table = self.catalog.table(record.table_name)
        for action in actions:
            if action.id is None:
                if action.op in ("index", "create"):
                    action.id = generate_id()
        ids = sorted({a.id for a in actions if a.id is not None})
        rows = conn.execute(
            text(
                f"SELECT id, version, seq_no, doc FROM {table} "
                'WHERE id = ANY(:ids) ORDER BY id COLLATE "C" FOR UPDATE'
            ),
            {"ids": ids},
        ).all()
        states: dict[str, _State] = {
            row.id: _State(True, row.version or 0, row.seq_no, row.doc) for row in rows
        }
        results: list[tuple[int, tuple[str, _Outcome]]] = []
        for action in actions:
            if action.id is None:
                outcome = _Outcome(
                    400,
                    {
                        "error": {
                            "type": "action_request_validation_exception",
                            "reason": "id is missing",
                        }
                    },
                )
            else:
                state = states.setdefault(action.id, _State(False))
                outcome = self._decide(action, state)
            outcome.body = {"_index": record.name, "_id": action.id, **outcome.body}
            results.append((action.position, (action.op, outcome)))

        dirty = {i: s for i, s in states.items() if s.dirty}
        if dirty:
            self._persist(conn, record, dirty, actions, results)
        return results

    def _decide(self, action: Action, state: _State) -> _Outcome:
        """Apply one action to the in-memory state of its document."""
        vtype = (action.version_type or "internal").lower()
        external = vtype in _EXTERNAL
        if action.version is not None and not external and vtype != "force":
            return _conflict_error(
                "internal versioning can not be used for optimistic concurrency "
                "control. Please use `if_seq_no` and `if_primary_term` instead",
                400,
                "action_request_validation_exception",
            )
        if action.if_seq_no is not None and (
            not state.exists
            or state.seq_no != action.if_seq_no
            or (action.if_primary_term or PRIMARY_TERM) != PRIMARY_TERM
        ):
            return _conflict_error(
                f"[{action.id}]: version conflict, required seqNo "
                f"[{action.if_seq_no}], primary term [{action.if_primary_term}]. "
                + (
                    f"current document has seqNo [{state.seq_no}] and primary term "
                    f"[{PRIMARY_TERM}]"
                    if state.exists
                    else "but no document was found"
                )
            )
        if external:
            if action.version is None:
                return _conflict_error(
                    "version type [external] requires a version",
                    400,
                    "action_request_validation_exception",
                )
            new_version = int(action.version)
            if state.exists and (
                new_version < state.version
                or (new_version == state.version and vtype != "external_gte")
            ):
                return _conflict_error(
                    f"[{action.id}]: version conflict, current version "
                    f"[{state.version}] is higher or equal to the one provided "
                    f"[{new_version}]"
                )
        else:
            new_version = state.version + 1 if state.exists else 1

        match action.op:
            case "delete":
                if not state.exists:
                    return _Outcome(
                        404,
                        {
                            "_version": new_version if external else 1,
                            "result": "not_found",
                            **_write_meta(state),
                        },
                    )
                state.exists, state.doc = False, None
                result = "deleted"
                status = 200
            case "create" if state.exists:
                return _conflict_error(
                    f"[{action.id}]: version conflict, document already exists "
                    f"(current version [{state.version}])"
                )
            case "update":
                body = action.source or {}
                if "script" in body:
                    return _conflict_error(
                        "scripted updates are not supported",
                        400,
                        "illegal_argument_exception",
                    )
                if not state.exists:
                    if body.get("doc_as_upsert") and "doc" in body:
                        state.doc = deepcopy(body["doc"])
                    elif "upsert" in body:
                        state.doc = deepcopy(body["upsert"])
                    else:
                        return _conflict_error(
                            f"[{action.id}]: document missing",
                            404,
                            "document_missing_exception",
                        )
                    result, status = "created", 201
                else:
                    merged = _deep_merge(state.doc or {}, body.get("doc") or {})
                    if merged == state.doc and body.get("detect_noop", True):
                        return _Outcome(
                            200,
                            {
                                "_version": state.version,
                                "result": "noop",
                                **_write_meta(state),
                            },
                        )
                    state.doc = merged
                    result, status = "updated", 200
                state.exists = True
            case _:
                if not isinstance(action.source, dict):
                    return _conflict_error(
                        "source must be an object", 400, "mapper_parsing_exception"
                    )
                result, status = ("updated", 200) if state.exists else ("created", 201)
                state.exists, state.doc = True, action.source
        state.version = new_version
        state.seq_no += 1
        state.dirty = True
        return _Outcome(
            status, {"_version": new_version, "result": result, **_write_meta(state)}
        )

    def _persist(
        self,
        conn: Connection,
        record: IndexRecord,
        dirty: dict[str, _State],
        actions: list[Action],
        results: list[tuple[int, tuple[str, _Outcome]]],
    ) -> None:
        """Project and write the final state of changed documents."""
        layout = self.catalog.layout(record)
        projections: dict[str, dict[str, Any]] = {}
        new_mappings: dict[str, Any] = {}
        failed: dict[str, MapperParsingError] = {}
        for doc_id, state in dirty.items():
            if not state.exists:
                continue
            try:
                proj, new = layout.project(state.doc or {})
            except MapperParsingError as exc:
                failed[doc_id] = exc
                continue
            projections[doc_id] = proj
            if new:
                new_mappings = merge_mappings(
                    {"properties": new_mappings}, {"properties": new}, strict=False
                )["properties"]
        if new_mappings:
            self.client.indices._put_mapping(
                conn, record.name, {"properties": new_mappings}
            )
            record = self.catalog.get_index(conn, record.name)  # type: ignore[assignment]
            assert record is not None
            layout = self.catalog.layout(record)
            for doc_id in projections:
                projections[doc_id], _ = layout.project(dirty[doc_id].doc or {})

        # Items whose document could not be indexed fail; others are written.
        for _, (_op, outcome) in results:
            doc_id = outcome.body.get("_id")
            if doc_id in failed and outcome.ok:
                exc = failed[doc_id]
                outcome.status = 400
                outcome.body = {
                    "_index": record.name,
                    "_id": doc_id,
                    "error": {"type": exc.error_type, "reason": exc.reason},
                }
        upserts = [i for i, s in dirty.items() if s.exists and i not in failed]
        deletes = [i for i, s in dirty.items() if not s.exists]
        table = self.catalog.table(record.table_name)
        # every write takes the next _seq_no of the index, in request order
        written = [i for i in dirty if i in upserts or i in deletes]
        numbers = (
            conn.execute(
                text(
                    f"SELECT nextval(CAST(:seq AS regclass)) "
                    f"FROM generate_series(1, {len(written)})"
                ),
                {"seq": seq_name(self.catalog.schema, record.table_name)},
            )
            .scalars()
            .all()
            if written
            else []
        )
        for doc_id, number in zip(written, numbers, strict=True):
            dirty[doc_id].seq_no = number
        for _, (_op, outcome) in results:
            doc_id = outcome.body.get("_id")
            if outcome.ok and doc_id in dirty and "_seq_no" in outcome.body:
                outcome.body["_seq_no"] = dirty[doc_id].seq_no
        if deletes:
            conn.execute(
                text(f"DELETE FROM {table} WHERE id = ANY(:ids)"), {"ids": deletes}
            )
        if upserts:
            types = layout.column_types()
            columns = list(types)
            names = ", ".join(quote_ident(c) for c in columns)
            values = ", ".join(f"CAST(:{c} AS {types[c]})" for c in columns)
            updates = ", ".join(
                f"{quote_ident(c)} = EXCLUDED.{quote_ident(c)}" for c in columns
            )
            statement = text(
                f"INSERT INTO {table} AS t (id, version, seq_no, doc, {names}) "
                f"VALUES (:id, :version, :seq_no, CAST(:doc AS jsonb), {values}) "
                "ON CONFLICT (id) DO UPDATE SET version = EXCLUDED.version, "
                f"seq_no = EXCLUDED.seq_no, doc = EXCLUDED.doc, {updates} "
                # never replace a newer external version written concurrently
                "WHERE t.version IS NULL OR t.version <= EXCLUDED.version "
                "OR :internal"
            )
            internal = not any(
                (a.version_type or "internal").lower() in _EXTERNAL for a in actions
            )
            batch = []
            for doc_id in upserts:
                state = dirty[doc_id]
                row: dict[str, Any] = {
                    "id": doc_id,
                    "version": state.version,
                    "seq_no": state.seq_no,
                    "doc": json.dumps(state.doc),
                    "internal": internal,
                }
                proj = projections[doc_id]
                for c in columns:
                    row[c] = column_value(types[c], proj.get(c))
                batch.append(row)
            conn.execute(statement, batch)

    # -- public API ----------------------------------------------------------

    @api
    def bulk(
        self, body: Any, index: str | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        """Bulk ``index``/``create``/``update``/``delete``."""
        start = time.monotonic()
        actions = parse_bulk(body, index)
        outcomes = self.execute(actions) if actions else []
        items = []
        for op, outcome in outcomes:
            item = dict(outcome.body)
            item["status"] = outcome.status
            if outcome.ok or (outcome.status == 404 and op == "delete"):
                item.setdefault("_shards", _shards())
            items.append({op: item})
        errors = any("error" in next(iter(i.values())) for i in items)
        return {
            "took": int((time.monotonic() - start) * 1000),
            "errors": errors,
            "items": items,
        }

    def _single(self, action: Action) -> dict[str, Any]:
        if isinstance(action.source, (dict, list)):
            action.source = jsonable(action.source)
        ((op, outcome),) = self.execute([action])
        if not outcome.ok:
            if "error" in outcome.body:
                err = outcome.body["error"]
                raise search_error(
                    outcome.status,
                    err["type"],
                    err["reason"],
                    index=outcome.body.get("_index"),
                )
            if outcome.status == 404:
                body = {**outcome.body, "_shards": _shards()}
                raise NotFoundError(404, outcome.body.get("result", "not_found"), body)
        return {**outcome.body, "_shards": _shards()}

    @api
    def index(
        self,
        index: str,
        body: dict[str, Any],
        id: str | None = None,
        op_type: str | None = None,
        version: int | None = None,
        version_type: str | None = None,
        if_seq_no: int | None = None,
        if_primary_term: int | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Index (create or replace) a document."""
        return self._single(
            Action(
                op="create" if op_type == "create" else "index",
                index=index,
                id=None if id is None else str(id),
                source=body,
                version=version,
                version_type=version_type,
                if_seq_no=if_seq_no,
                if_primary_term=if_primary_term,
            )
        )

    @api
    def create(
        self, index: str, id: str, body: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        """Create a document; fails with 409 if it exists."""
        return self._single(
            Action(
                op="create",
                index=index,
                id=str(id),
                source=body,
                version=kwargs.get("version"),
                version_type=kwargs.get("version_type"),
            )
        )

    @api
    def update(
        self, index: str, id: str, body: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        """Partial update (``doc``, ``doc_as_upsert``, ``upsert``)."""
        return self._single(
            Action(
                op="update",
                index=index,
                id=str(id),
                source=body,
                if_seq_no=kwargs.get("if_seq_no"),
                if_primary_term=kwargs.get("if_primary_term"),
            )
        )

    @api
    def delete(
        self,
        index: str,
        id: str,
        version: int | None = None,
        version_type: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Delete a document; 404 if it does not exist."""
        return self._single(
            Action(
                op="delete",
                index=index,
                id=str(id),
                version=version,
                version_type=version_type,
                if_seq_no=kwargs.get("if_seq_no"),
                if_primary_term=kwargs.get("if_primary_term"),
            )
        )

    # -- reads ---------------------------------------------------------------

    def _fetch(
        self, conn: Connection, record: IndexRecord, ids: Iterable[str]
    ) -> dict[str, Any]:
        rows = conn.execute(
            text(
                "SELECT id, version, seq_no, doc FROM "
                f"{self.catalog.table(record.table_name)} WHERE id = ANY(:ids)"
            ),
            {"ids": list(ids)},
        )
        return {row.id: row for row in rows}

    @staticmethod
    def _doc_response(
        record_name: str, doc_id: str, row: Any, includes: Any, excludes: Any
    ) -> dict[str, Any]:
        if row is None:
            return {"_index": record_name, "_id": doc_id, "found": False}
        response = {
            "_index": record_name,
            "_id": doc_id,
            "_version": row.version,
            "_seq_no": row.seq_no,
            "_primary_term": PRIMARY_TERM,
            "found": True,
        }
        source = filter_source(row.doc, includes, excludes)
        if source is not None:
            response["_source"] = source
        return response

    @api
    def get(self, index: str, id: str, **kwargs: Any) -> dict[str, Any]:
        """Get a document by id; 404 if missing."""
        includes, excludes = source_params(kwargs)
        with self.catalog.begin() as conn:
            record = self.read_index(conn, index)
            row = self._fetch(conn, record, [str(id)]).get(str(id))
        response = self._doc_response(record.name, str(id), row, includes, excludes)
        if not response["found"]:
            raise NotFoundError(404, "document_missing", response)
        return response

    @api
    def get_source(self, index: str, id: str, **kwargs: Any) -> dict[str, Any]:
        """The ``_source`` of a document."""
        return self.get(index, id, **kwargs).get("_source", {})

    @api
    def exists(self, index: str, id: str, **kwargs: Any) -> bool:
        """Whether a document exists."""
        try:
            self.get(index, id, _source=False)
        except TransportError as exc:
            if exc.status_code == 404:
                return False
            raise
        return True

    @api
    def mget(
        self, body: dict[str, Any], index: str | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        """Get several documents (``docs`` or ``ids``)."""
        includes, excludes = source_params(kwargs)
        specs = [
            {
                "_index": d.get("_index", index),
                "_id": str(d["_id"]),
                "_source": d.get("_source"),
            }
            for d in body.get("docs", [])
        ] + [
            {"_index": index, "_id": str(i), "_source": None}
            for i in body.get("ids", [])
        ]
        docs = []
        with self.catalog.begin() as conn:
            for spec in specs:
                try:
                    record = self.read_index(conn, spec["_index"])
                except TransportError as exc:
                    docs.append(
                        {
                            "_index": spec["_index"],
                            "_id": spec["_id"],
                            "error": (
                                exc.info.get("error")
                                if isinstance(exc.info, dict)
                                else str(exc)
                            ),
                        }
                    )
                    continue
                row = self._fetch(conn, record, [spec["_id"]]).get(spec["_id"])
                inc, exc_ = includes, excludes
                if spec["_source"] is not None:
                    inc, exc_ = source_params({"_source": spec["_source"]})
                docs.append(
                    self._doc_response(record.name, spec["_id"], row, inc, exc_)
                )
        return {"docs": docs}


def _meta(meta: dict[str, Any], key: str) -> Any:
    """Bulk metadata value; ``version`` and ``_version`` are both accepted."""
    return meta.get(key, meta.get(f"_{key}"))


def _shards() -> dict[str, int]:
    return {"total": 1, "successful": 1, "failed": 0}


def _write_meta(state: _State) -> dict[str, Any]:
    return {"_seq_no": max(state.seq_no, 0), "_primary_term": PRIMARY_TERM}


def _conflict_error(
    reason: str,
    status: int = 409,
    error_type: str = "version_conflict_engine_exception",
) -> _Outcome:
    return _Outcome(status, {"error": {"type": error_type, "reason": reason}})
