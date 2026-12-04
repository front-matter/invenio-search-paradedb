"""Exceptions raised by invenio-search-paradedb."""


class ParadeDBError(Exception):
    """Base class for all invenio-search-paradedb errors."""


class ExtensionNotInstalledError(ParadeDBError):
    """The ``pg_search`` extension is missing or older than supported."""


class UnsupportedQueryError(ParadeDBError):
    """A search DSL construct cannot be translated to ParadeDB SQL."""


class UnsupportedMappingError(ParadeDBError):
    """A search mapping cannot be translated to a ParadeDB BM25 index."""


class ConfigurationError(ParadeDBError):
    """The application configuration is missing or invalid."""
