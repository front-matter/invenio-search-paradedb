"""ParadeDB (PostgreSQL pg_search) search backend for Invenio."""

from .ext import InvenioSearchParadeDB

__version__ = "0.1.0.dev0"

__all__ = ("InvenioSearchParadeDB", "__version__")
