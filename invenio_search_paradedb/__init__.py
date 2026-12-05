"""ParadeDB (PostgreSQL pg_search) search backend for Invenio."""

from .ext import InvenioSearchParadeDB

__version__ = "0.2.1"

__all__ = ("InvenioSearchParadeDB", "__version__")
