"""OpenSearch-compatible client facade backed by ParadeDB.

Implements the subset of the ``opensearchpy.OpenSearch`` API that
invenio-search and InvenioRDM use: ``info``, ``ping``, ``cluster.*``,
``indices.*``, documents (``index``, ``create``, ``update``, ``delete``,
``bulk``, ``get``, ``mget``) and search (``search``, ``count``, ``scroll``,
``clear_scroll``, ``delete_by_query``). Aggregations follow in phase 4; see
DEVELOPMENT_PLAN.md.
"""

from typing import Any

from opensearchpy.serializer import JSONSerializer
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from ._logging import get_logger
from .catalog import Catalog
from .documents import Documents
from .exceptions import ExtensionNotInstalledError
from .extension import installed_version
from .fallback import FallbackPolicy
from .indices import IndicesClient
from .responses import api
from .search import Searcher

log = get_logger()

DISTRIBUTION = "paradedb"


class ClusterClient:
    """The ``client.cluster`` namespace."""

    def __init__(self, client: "ParadeDBClient") -> None:
        """Bind to the parent client."""
        self._indices = client.indices

    @api
    def health(self, **kwargs: Any) -> dict[str, Any]:
        """Report ``green``; PostgreSQL has no shard allocation to wait for.

        Accepts and ignores OpenSearch parameters such as ``wait_for_status``.
        """
        return {"cluster_name": DISTRIBUTION, "status": "green", "timed_out": False}

    @api
    def put_component_template(
        self, name: str, body: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        """Create or replace a component template."""
        return self._indices._put("component", name, body)

    @api
    def get_component_template(
        self, name: str | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        """Component templates."""
        return {
            "component_templates": [
                {"name": n, "component_template": t}
                for n, t in self._indices._get("component", name).items()
            ]
        }

    @api
    def exists_component_template(self, name: str, **kwargs: Any) -> bool:
        """Whether a component template exists."""
        return self._indices._exists("component", name)

    @api
    def delete_component_template(self, name: str, **kwargs: Any) -> dict[str, Any]:
        """Delete a component template."""
        return self._indices._delete("component", name)


class Transport:
    """Stand-in for ``OpenSearch.transport``; helpers use its serializer."""

    def __init__(self) -> None:
        """Use opensearch-py's JSON serializer."""
        self.serializer = JSONSerializer()


class ParadeDBClient:
    """OpenSearch-compatible client storing documents in ParadeDB."""

    def __init__(
        self,
        engine: Engine,
        schema: str,
        strict: bool = True,
        sort_fields: list[str] | None = None,
        fallback: FallbackPolicy | None = None,
    ) -> None:
        """Create the facade.

        :param engine: SQLAlchemy engine for the ParadeDB database.
        :param schema: Schema holding the catalog and the document tables.
        :param strict: Reject queries the translator does not support
            (``SEARCH_PARADEDB_STRICT_QUERIES``) instead of ignoring them.
        :param sort_fields: Default ``index.paradedb.sort_fields`` of new
            indices, e.g. ``["-created", "created"]``.
        :param fallback: How search parts evaluated in SQL are reported and
            bounded (``SEARCH_PARADEDB_FALLBACK*``); the defaults if ``None``.
        """
        self.engine = engine
        self.schema = schema
        self.strict = strict
        self.sort_fields = list(sort_fields or [])
        self.fallback = fallback or FallbackPolicy()
        # Evaluate eligible aggregations inside ParadeDB (pdb.agg).
        self.aggregation_pushdown = True
        self.catalog = Catalog(engine, schema)
        self.indices = IndicesClient(self)
        self.cluster = ClusterClient(self)
        self.transport = Transport()
        self._documents = Documents(self)
        self._searcher = Searcher(self)
        # Document APIs, with opensearch-py's signatures.
        self.index = self._documents.index
        self.create = self._documents.create
        self.update = self._documents.update
        self.delete = self._documents.delete
        self.bulk = self._documents.bulk
        self.get = self._documents.get
        self.get_source = self._documents.get_source
        self.exists = self._documents.exists
        self.mget = self._documents.mget

    @api
    def search(
        self,
        body: dict[str, Any] | None = None,
        index: Any = None,
        **params: Any,
    ) -> dict[str, Any]:
        """Search, like ``OpenSearch.search`` (``scroll`` opens a scroll)."""
        return self._searcher.search(index, body, _search_params(params))

    @api
    def count(
        self, body: dict[str, Any] | None = None, index: Any = None, **params: Any
    ) -> dict[str, Any]:
        """Count matching documents."""
        total = self._searcher.count(index, body, params)
        return {
            "count": total,
            "_shards": {"total": 1, "successful": 1, "skipped": 0, "failed": 0},
        }

    @api
    def scroll(
        self,
        body: dict[str, Any] | None = None,
        scroll_id: str | None = None,
        scroll: str | None = None,
        **params: Any,
    ) -> dict[str, Any]:
        """Next page of a scroll."""
        body = body or {}
        scroll_id = body.get("scroll_id", scroll_id)
        if scroll_id is None:
            raise ValueError("scroll_id is required")
        return self._searcher.scroll(scroll_id, body.get("scroll", scroll))

    @api
    def clear_scroll(
        self,
        body: dict[str, Any] | None = None,
        scroll_id: str | list[str] | None = None,
        **params: Any,
    ) -> dict[str, Any]:
        """Free scroll contexts."""
        ids = (body or {}).get("scroll_id", scroll_id)
        if isinstance(ids, str):
            ids = ids.split(",")
        return self._searcher.clear_scroll(ids)

    @api
    def delete_by_query(
        self, index: Any, body: dict[str, Any], **params: Any
    ) -> dict[str, Any]:
        """Delete matching documents."""
        return self._searcher.delete_by_query(index, body)

    @api
    def info(self, **kwargs: Any) -> dict[str, Any]:
        """Return server information shaped like OpenSearch's ``GET /``.

        ``version.number`` is the installed ``pg_search`` version. Whether it
        is recent enough is checked by ``ParadeDBBackend.is_compatible``
        (``invenio index check``).

        :raises ExtensionNotInstalledError: if ``pg_search`` is missing.
        """
        with self.engine.connect() as conn:
            version = installed_version(conn)
        if version is None:
            raise ExtensionNotInstalledError(
                "pg_search extension is not installed; use a ParadeDB image or run "
                "'CREATE EXTENSION pg_search'"
            )
        return {
            "name": self.engine.url.database,
            "cluster_name": DISTRIBUTION,
            "version": {"distribution": DISTRIBUTION, "number": version},
            "tagline": "ParadeDB pg_search",
        }

    def ping(self, **kwargs: Any) -> bool:
        """Return whether the database is reachable."""
        try:
            with self.engine.connect() as conn:
                conn.exec_driver_sql("SELECT 1")
        except SQLAlchemyError as exc:
            log.warning("ParadeDB ping failed", error=str(exc))
            return False
        return True


def _search_params(params: dict[str, Any]) -> dict[str, Any]:
    """Search request parameters (the ``api`` decorator drops transport ones)."""
    if "from_" in params:
        params["from"] = params.pop("from_")
    return params
