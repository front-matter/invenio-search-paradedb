"""ParadeDB (PostgreSQL pg_search) search backend for Invenio."""

from .ext import InvenioSearchParadeDB

__version__ = "0.3.0"

__all__ = ("InvenioSearchParadeDB", "__version__")
