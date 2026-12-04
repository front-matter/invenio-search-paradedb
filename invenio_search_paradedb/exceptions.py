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


class MapperParsingError(ParadeDBError):
    """A document value cannot be indexed with the index mapping.

    Corresponds to OpenSearch's ``mapper_parsing_exception`` (HTTP 400).
    """

    def __init__(self, reason: str, error_type: str = "mapper_parsing_exception"):
        """Store the OpenSearch error type alongside the reason."""
        super().__init__(reason)
        self.reason = reason
        self.error_type = error_type


class MappingConflictError(ParadeDBError):
    """A mapping update changes an existing field (OpenSearch HTTP 400)."""
