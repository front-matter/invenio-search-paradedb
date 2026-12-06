"""ParadeDB (PostgreSQL pg_search) search backend for Invenio."""

from .ext import InvenioSearchParadeDB

__version__ = "0.4.5"

__all__ = ("InvenioSearchParadeDB", "__version__")
