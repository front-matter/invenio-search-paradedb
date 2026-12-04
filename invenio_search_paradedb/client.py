"""OpenSearch-compatible client facade backed by ParadeDB.

Implements the subset of the ``opensearchpy.OpenSearch`` API that
invenio-search and InvenioRDM use: ``info``, ``ping``, ``cluster.*`` and
``indices.*`` so far. Documents and search follow in phase 3; see
DEVELOPMENT_PLAN.md.
"""

from typing import Any

import structlog
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from .catalog import Catalog
from .exceptions import ExtensionNotInstalledError
from .extension import installed_version
from .indices import IndicesClient
from .responses import api

log = structlog.get_logger().bind(service="invenio-search-paradedb")

DISTRIBUTION = "paradedb"


class ClusterClient:
    """The ``client.cluster`` namespace."""

    def __init__(self, client: ParadeDBClient) -> None:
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


class ParadeDBClient:
    """OpenSearch-compatible client storing documents in ParadeDB."""

    def __init__(self, engine: Engine, schema: str) -> None:
        """Create the facade.

        :param engine: SQLAlchemy engine for the ParadeDB database.
        :param schema: Schema holding the catalog and the document tables.
        """
        self.engine = engine
        self.schema = schema
        self.catalog = Catalog(engine, schema)
        self.indices = IndicesClient(self)
        self.cluster = ClusterClient(self)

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
