"""The ``percolate`` query: which stored queries match given documents.

invenio-oaiserver stores each OAI-PMH set's query as a document
(``{"query": {...}}``, field type ``percolator``) in the records index, and
percolates records to find their sets.

ParadeDB has no percolator, so the query is rewritten before the search
runs: inside a savepoint, the candidate documents are inserted into the
index's own table under temporary ids, every stored query is run against
just those rows, and the savepoint is rolled back. ParadeDB sees the
transaction's own uncommitted rows, and nothing of them survives the
rollback. The ``percolate`` clause is then replaced by a query for the
matching stored-query documents, and the response reports
``fields._percolator_document_slot`` like OpenSearch.
"""

import json
import uuid
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from ._logging import get_logger
from .ddl import quote_ident
from .exceptions import MapperParsingError, UnsupportedQueryError
from .mapping import Kind
from .query import Params, QueryCompiler

log = get_logger()

Slots = dict[tuple[str, str], list[int]]


def contains_percolate(query: Any) -> bool:
    """Whether a query uses ``percolate`` anywhere."""
    if isinstance(query, dict):
        return "percolate" in query or any(
            contains_percolate(v) for v in query.values()
        )
    if isinstance(query, list):
        return any(contains_percolate(v) for v in query)
    return False


class Percolator:
    """Evaluate ``percolate`` clauses for a set of index tables."""

    def __init__(
        self,
        conn: Connection,
        targets: Iterable[Any],
        table_of: Any,
        now: datetime,
        strict: bool,
        fetch_document: Any,
    ) -> None:
        """Bind to the searched indices.

        :param targets: Search targets (with ``record`` and ``layout``).
        :param table_of: Returns the quoted table name of a target.
        :param fetch_document: ``(index, id) -> source`` for ``index``/``id``
            percolation.
        """
        self.conn = conn
        self.targets = list(targets)
        self.table_of = table_of
        self.now = now
        self.strict = strict
        self.fetch_document = fetch_document
        self.slots: Slots = {}

    def rewrite(self, query: Any) -> Any:
        """Replace every ``percolate`` clause by the stored queries it matches."""
        if isinstance(query, list):
            return [self.rewrite(q) for q in query]
        if not isinstance(query, dict):
            return query
        if "percolate" in query and len(query) == 1:
            return self._percolate(query["percolate"])
        return {k: self.rewrite(v) for k, v in query.items()}

    def _documents(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "documents" in params:
            return list(params["documents"])
        if "document" in params:
            return [params["document"]]
        if "index" in params and "id" in params:
            doc = self.fetch_document(params["index"], str(params["id"]))
            return [doc] if doc is not None else []
        raise UnsupportedQueryError(
            "[percolate] needs [documents], [document] or [index] and [id]"
        )

    def _percolate(self, params: dict[str, Any]) -> dict[str, Any]:
        field = params.get("field")
        if not field:
            raise UnsupportedQueryError("[percolate] needs a [field]")
        documents = self._documents(params)
        matches: list[dict[str, Any]] = []
        for target in self.targets:
            spec = target.layout.fields.get(field)
            if spec is None or spec.kind is not Kind.PERCOLATOR:
                continue
            found = self._match(target, spec, documents)
            for stored_id, slots in found.items():
                self.slots[(target.record.name, stored_id)] = slots
            if found:
                matches.append(
                    {
                        "bool": {
                            "filter": [
                                {"ids": {"values": sorted(found)}},
                                {"term": {"_index": target.record.name}},
                            ]
                        }
                    }
                )
        if not matches:
            return {"match_none": {}}
        return {"bool": {"should": matches, "minimum_should_match": 1}}

    def _match(
        self, target: Any, spec: Any, documents: list[dict[str, Any]]
    ) -> dict[str, list[int]]:
        """Stored query id -> slots of the documents it matches."""
        table = self.table_of(target)
        layout = target.layout
        stored = self.conn.execute(
            text(
                f"SELECT t.id, t.doc #> CAST(:path AS text[]) AS q FROM {table} AS t "
                f'WHERE (t."{spec.column}" ->> :marker) @@@ pdb.exists()'
            ),
            {"path": spec.path.split("."), "marker": spec.path},
        ).all()
        if not stored or not documents:
            return {}

        prefix = f"__percolate__{uuid.uuid4().hex}_"
        columns = list(layout.columns)
        names = ", ".join(quote_ident(c) for c in columns)
        values = ", ".join(f"CAST(:{c} AS jsonb)" for c in columns)
        insert = text(
            f"INSERT INTO {table} (id, version, seq_no, doc, {names}) "
            f"VALUES (:id, 0, 0, CAST(:doc AS jsonb), {values})"
        )
        rows = []
        for slot, document in enumerate(documents):
            try:
                projections, _ = layout.project(document)
            except MapperParsingError:
                continue  # a document the mapping rejects matches nothing
            row = {"id": f"{prefix}{slot}", "doc": json.dumps(document)}
            for c in columns:
                row[c] = json.dumps(projections[c]) if c in projections else None
            rows.append(row)
        if not rows:
            return {}

        found: dict[str, list[int]] = {}
        savepoint = self.conn.begin_nested()
        try:
            self.conn.execute(insert, rows)
            temporary = [r["id"] for r in rows]
            for stored_id, stored_query in stored:
                if not isinstance(stored_query, dict):
                    continue
                params = Params()
                compiler = QueryCompiler(
                    layout, params, target.record.name, self.now, self.strict, table
                )
                try:
                    predicate = compiler.compile(stored_query).predicate()
                except UnsupportedQueryError as exc:
                    log.warning(
                        "stored query cannot be percolated",
                        index=target.record.name,
                        id=stored_id,
                        error=str(exc),
                    )
                    continue
                params.values["_ids"] = temporary
                hits = self.conn.execute(
                    text(
                        f"SELECT t.id FROM {table} AS t WHERE {predicate} "
                        "AND t.id = ANY(:_ids)"
                    ),
                    params.values,
                ).all()
                slots = sorted(int(h.id[len(prefix) :]) for h in hits)
                if slots:
                    found[stored_id] = slots
        finally:
            savepoint.rollback()
        return found
