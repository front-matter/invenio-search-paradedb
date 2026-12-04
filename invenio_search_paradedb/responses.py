"""OpenSearch-compatible errors and request-parameter handling.

Invenio code catches ``opensearchpy`` exceptions (``NotFoundError``,
``RequestError``, …) and reads ``e.info["error"]["reason"]``, and passes
``ignore=[400, 404]`` to turn errors into response bodies. The facade raises
the same exception classes with the same body shape.
"""

import functools
import json
from collections.abc import Callable
from typing import Any

from opensearchpy.exceptions import (
    ConflictError,
    NotFoundError,
    RequestError,
    TransportError,
)
from opensearchpy.serializer import JSONSerializer

_EXCEPTIONS: dict[int, type[TransportError]] = {
    400: RequestError,
    404: NotFoundError,
    409: ConflictError,
}

# Transport-level keyword arguments of opensearch-py that have no meaning for
# a database-backed client.
TRANSPORT_PARAMS = frozenset(
    {
        "params",
        "headers",
        "request_timeout",
        "opaque_id",
        "timeout",
        "master_timeout",
        "cluster_manager_timeout",
        "wait_for_active_shards",
        "wait_if_ongoing",
        "force",
        "pretty",
        "human",
        "error_trace",
        "filter_path",
        "include_type_name",
        "flat_settings",
        "local",
        "allow_no_indices",
        "expand_wildcards",
        "ignore_unavailable",
        "create",
        "cause",
        "order",
        "preserve_existing",
        "include_defaults",
        # search and document requests
        "preference",
        "routing",
        "search_type",
        "request_cache",
        "allow_partial_search_results",
        "typed_keys",
        "batched_reduce_size",
        "ccs_minimize_roundtrips",
        "max_concurrent_shard_requests",
        "pre_filter_shard_size",
        "refresh",
        "realtime",
        "wait_for_completion",
        "conflicts",
        "scroll_size",
        "slices",
        "requests_per_second",
        "pipeline",
        "require_alias",
        "retry_on_conflict",
        "stored_fields",
        "analyze_wildcard",
        "lenient",
    }
)


def error_body(status: int, error_type: str, reason: str, **extra: Any) -> dict:
    """Build an OpenSearch error response body."""
    cause = {"type": error_type, "reason": reason, **extra}
    return {"error": {"root_cause": [cause], **cause}, "status": status}


def search_error(
    status: int, error_type: str, reason: str, **extra: Any
) -> TransportError:
    """Create the ``opensearchpy`` exception for an error response."""
    cls = _EXCEPTIONS.get(status, TransportError)
    return cls(status, error_type, error_body(status, error_type, reason, **extra))


def index_not_found(name: str) -> TransportError:
    """``index_not_found_exception`` (404)."""
    return search_error(
        404,
        "index_not_found_exception",
        f"no such index [{name}]",
        index=name,
        **{"resource.type": "index_or_alias", "resource.id": name},
    )


_SERIALIZER = JSONSerializer()


def jsonable(body: Any) -> Any:
    """A request body as JSON, like opensearch-py would send it.

    opensearch-py serialises bodies with its JSONSerializer, which accepts
    UUIDs, dates, Decimals and other values plain ``json`` does not; Invenio
    relies on that (e.g. UUIDs in term queries).
    """
    return json.loads(_SERIALIZER.dumps(body))


def api(func: Callable[..., Any]) -> Callable[..., Any]:
    """Handle opensearch-py's ``ignore`` and transport keyword arguments.

    With ``ignore=404`` (or a list of statuses), an error with that status is
    returned as its response body instead of being raised.
    """

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        ignore = kwargs.pop("ignore", None) or ()
        if isinstance(ignore, int):
            ignore = (ignore,)
        for key in TRANSPORT_PARAMS:
            kwargs.pop(key, None)
        if isinstance(kwargs.get("body"), (dict, list)):
            kwargs["body"] = jsonable(kwargs["body"])
        try:
            return func(*args, **kwargs)
        except TransportError as exc:
            if exc.status_code in ignore:
                return exc.info
            raise

    return wrapper


def ack(**extra: Any) -> dict[str, Any]:
    """``{"acknowledged": true}`` response."""
    return {"acknowledged": True, **extra}


def shards() -> dict[str, Any]:
    """Shard summary of refresh/flush responses (a single, local shard)."""
    return {"_shards": {"total": 1, "successful": 1, "failed": 0}}
