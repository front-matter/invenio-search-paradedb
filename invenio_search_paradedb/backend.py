"""ParadeDB implementation of the invenio-search backend interface.

Skeleton only. The interface it implements is defined in invenio-search as
part of phase 1 of DEVELOPMENT_PLAN.md; methods are filled in during
phases 2-4.
"""

from typing import Any

from flask import Flask


class ParadeDBBackend:
    """Search backend storing documents in PostgreSQL with BM25 indexes."""

    name = "paradedb"

    def __init__(self, app: Flask) -> None:
        """Bind the backend to a Flask application."""
        self.app = app

    def client(self) -> Any:
        """Return an OpenSearch-compatible client facade (phase 3)."""
        raise NotImplementedError("ParadeDB client facade not implemented yet")

    def mappings_subfolder(self) -> str:
        """Folder from which modules' search mappings are loaded.

        ParadeDB reuses the OpenSearch 2 mappings shipped by InvenioRDM modules
        and translates them to BM25 index definitions (phase 2).
        """
        return "os-v2"
