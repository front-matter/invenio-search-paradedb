"""ParadeDB implementation of the invenio-search backend interface.

Selected with ``SEARCH_BACKEND = "paradedb"``. The interface is
``invenio_search.backends.base.SearchBackend`` (phase 1 of
DEVELOPMENT_PLAN.md).
"""

import threading
import warnings
from collections.abc import Mapping, Sequence
from importlib.resources import files
from typing import Any

from flask import Flask
from invenio_search.backends.base import SearchBackend
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

from .client import DISTRIBUTION, ParadeDBClient
from .config import SEARCH_PARADEDB_MIN_EXTENSION_VERSION, SEARCH_PARADEDB_SCHEMA
from .exceptions import ConfigurationError
from .extension import parse_version
from .fallback import FallbackPolicy

MAPPING_FOLDERS = ("os-v2", "os-v1", "v7")

_engines: dict[str, Engine] = {}
_engines_lock = threading.Lock()


def shared_engine(uri: str) -> Engine:
    """One engine (and connection pool) per database URI and process.

    Flask apps are cheap to create (tests create one per module); their
    clients share the pool instead of each opening new connections.
    """
    with _engines_lock:
        engine = _engines.get(uri)
        if engine is None:
            engine = _engines[uri] = create_engine(uri, pool_pre_ping=True)
        return engine


def application_engine(app: Flask) -> Engine | None:
    """invenio-db's engine (and connection pool) of ``app``, if available."""
    db_ext = app.extensions.get("sqlalchemy")
    if db_ext is None:
        return None
    try:
        with app.app_context():
            return db_ext.engine
    except (RuntimeError, KeyError):
        return None


def sort_option_fields(config: Mapping[str, Any]) -> list[str]:
    """Signed sort fields of all ``*_SORT_OPTIONS`` settings.

    InvenioRDM's sort options look like ``{"newest": {"fields":
    ["-created"]}}``; ``_score`` and other meta fields are skipped.
    """
    fields: dict[str, None] = {}
    for key in sorted(config):
        options = config[key]
        if not key.endswith("_SORT_OPTIONS") or not isinstance(options, dict):
            continue
        for option in options.values():
            names = option.get("fields") if isinstance(option, dict) else None
            for name in names if isinstance(names, list) else []:
                if isinstance(name, str) and not name.lstrip("+-").startswith("_"):
                    fields[name] = None
    return list(fields)


class ParadeDBBackend(SearchBackend):
    """Search backend storing documents in PostgreSQL with BM25 indexes."""

    name = "paradedb"
    # Filled in as the facade grows (templates in phase 2, scroll in phase 3).
    capabilities = frozenset()

    @property
    def distribution(self) -> str:
        """Distribution reported by :meth:`ParadeDBClient.info`."""
        return DISTRIBUTION

    @property
    def _min_extension_version(self) -> str:
        return self.app.config.get(
            "SEARCH_PARADEDB_MIN_EXTENSION_VERSION",
            SEARCH_PARADEDB_MIN_EXTENSION_VERSION,
        )

    @property
    def version(self) -> tuple[int, ...]:
        """Minimum supported ``pg_search`` version."""
        return parse_version(self._min_extension_version)

    def build_client(self) -> ParadeDBClient:
        """Build the facade for ``SEARCH_PARADEDB_DATABASE_URI``.

        Without it, search uses the application database
        (``SQLALCHEMY_DATABASE_URI``) through invenio-db's engine, so each
        process has one connection pool for both.

        :raises ConfigurationError: if neither URI is configured.
        """
        config = self.app.config
        separate = config.get("SEARCH_PARADEDB_DATABASE_URI")
        uri = separate or config.get("SQLALCHEMY_DATABASE_URI")
        if not uri:
            raise ConfigurationError(
                "Set SEARCH_PARADEDB_DATABASE_URI or SQLALCHEMY_DATABASE_URI"
            )
        engine = None if separate else application_engine(self.app)
        sort = config.get("SEARCH_PARADEDB_SORT_FIELDS")
        return ParadeDBClient(
            engine=engine or shared_engine(uri),
            schema=config.get("SEARCH_PARADEDB_SCHEMA", SEARCH_PARADEDB_SCHEMA),
            strict=config.get("SEARCH_PARADEDB_STRICT_QUERIES", True),
            sort_fields=sort_option_fields(config) if sort is None else sort,
            fallback=FallbackPolicy.from_config(config),
        )

    def mappings_subfolder(self, module: str) -> str:
        """Folder from which modules' search mappings are loaded.

        ParadeDB translates the OpenSearch 2 mappings shipped by InvenioRDM
        modules. Like invenio-search's OpenSearch backend, it falls back to
        older folders (``os-v1``, Elasticsearch ``v7``) for modules without
        ``os-v2`` mappings.
        """
        try:
            package = files(module)
        except ModuleNotFoundError:
            return MAPPING_FOLDERS[0]
        for subfolder in MAPPING_FOLDERS:
            if (package / subfolder).is_dir():
                if subfolder != MAPPING_FOLDERS[0]:
                    warnings.warn(
                        f"OpenSearch v2 mappings not found in {module}, using "
                        f"{subfolder} mappings. Please add os-v2 mappings.",
                        stacklevel=2,
                    )
                return subfolder
        return MAPPING_FOLDERS[0]

    def cluster_info(self, client: ParadeDBClient) -> tuple[str, list[int]]:
        """Return ``("paradedb", <pg_search version>)``."""
        version = client.info()["version"]
        return version["distribution"], list(parse_version(version["number"]))

    def is_compatible(
        self, cluster_distribution: str, cluster_version: Sequence[int]
    ) -> bool:
        """Whether the server runs ``pg_search`` at or above the minimum."""
        return cluster_distribution == DISTRIBUTION and tuple(cluster_version) >= tuple(
            self.version
        )
