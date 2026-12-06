import os
import signal
import warnings
from collections.abc import Iterator

import pytest
from click.testing import CliRunner
from flask import Flask
from flask.cli import ScriptInfo
from invenio_search import InvenioSearch
from invenio_search.backends import resolve_backend
from invenio_search.cli import index as index_cmd
from sqlalchemy import text

from invenio_search_paradedb import InvenioSearchParadeDB
from invenio_search_paradedb.backend import ParadeDBBackend, shared_engine
from invenio_search_paradedb.client import ParadeDBClient
from invenio_search_paradedb.exceptions import ConfigurationError


def _search_app(**config: object) -> Flask:
    app = Flask("testapp")
    app.config.update(TESTING=True, SEARCH_BACKEND="paradedb", **config)
    InvenioSearchParadeDB(app)
    InvenioSearch(app, entry_point_group_mappings=None)
    return app


@pytest.fixture
def live_app() -> Iterator[Flask]:
    uri = os.environ.get("PARADEDB_TEST_URI")
    if not uri:
        pytest.skip("PARADEDB_TEST_URI not set")
    app = _search_app(SEARCH_PARADEDB_DATABASE_URI=uri)
    with app.app_context():
        yield app
    app.extensions["invenio-search"].client.engine.dispose()


def test_entry_point_resolves() -> None:
    assert resolve_backend("paradedb") is ParadeDBBackend


def test_backend_selected_by_config() -> None:
    app = _search_app()
    backend = app.extensions["invenio-search"].backend
    assert isinstance(backend, ParadeDBBackend)
    assert backend.distribution == "paradedb"
    assert backend.version == (0, 27, 1)
    assert backend.mappings_subfolder("any.module") == "os-v2"


def test_build_client_needs_database_uri() -> None:
    app = _search_app()
    with pytest.raises(ConfigurationError):
        app.extensions["invenio-search"]._client_builder()


@pytest.mark.parametrize(
    ("config", "expected_db"),
    [
        ({"SQLALCHEMY_DATABASE_URI": "postgresql+psycopg2://u:p@h/records"}, "records"),
        (
            {
                "SQLALCHEMY_DATABASE_URI": "postgresql+psycopg2://u:p@h/records",
                "SEARCH_PARADEDB_DATABASE_URI": "postgresql+psycopg2://u:p@h/search",
            },
            "search",
        ),
    ],
)
def test_build_client_uri_precedence(config: dict, expected_db: str) -> None:
    app = _search_app(**config)
    client = app.extensions["invenio-search"].client
    assert isinstance(client, ParadeDBClient)
    assert client.engine.url.database == expected_db
    assert client.schema == "search"


@pytest.mark.parametrize(
    ("distribution", "version", "expected"),
    [
        ("paradedb", [0, 27, 1], True),
        ("paradedb", [0, 27, 0], False),
        ("paradedb", [0, 26, 8], False),
        ("paradedb", [1, 0], True),
        ("paradedb", [0, 24, 9], False),
        ("opensearch", [2, 19, 1], False),
    ],
)
def test_is_compatible(distribution: str, version: list[int], expected: bool) -> None:
    backend = ParadeDBBackend(_search_app())
    assert backend.is_compatible(distribution, version) is expected


@pytest.mark.paradedb
def test_live_cluster_info(live_app: Flask) -> None:
    state = live_app.extensions["invenio-search"]
    assert state.cluster_distribution == "paradedb"
    assert state.cluster_version >= [0, 27, 1]
    assert state.client.ping() is True
    assert state.client.cluster.health(wait_for_status="yellow")["status"] == "green"


@pytest.mark.paradedb
@pytest.mark.parametrize(
    ("min_version", "exit_ok"),
    [("0.27.1", True), ("999.0.0", False)],
)
def test_live_index_check(live_app: Flask, min_version: str, exit_ok: bool) -> None:
    live_app.config["SEARCH_PARADEDB_MIN_EXTENSION_VERSION"] = min_version
    result = CliRunner().invoke(
        index_cmd, ["check"], obj=ScriptInfo(create_app=lambda: live_app)
    )
    assert (result.exit_code == 0) is exit_ok, result.output


@pytest.mark.parametrize(
    ("folders", "expected"),
    [(["os-v2", "v7"], "os-v2"), (["v6", "v7"], "v7"), (["os-v1"], "os-v1")],
)
def test_mappings_subfolder_fallback(
    tmp_path, monkeypatch: pytest.MonkeyPatch, folders: list[str], expected: str
) -> None:
    """Modules without os-v2 mappings fall back like the OpenSearch backend."""
    package = tmp_path / f"pkg_{expected.replace('-', '_')}_{len(folders)}"
    for folder in folders:
        (package / folder).mkdir(parents=True)
    (package / "__init__.py").touch()
    monkeypatch.syspath_prepend(str(tmp_path))
    backend = ParadeDBBackend(_search_app())
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert backend.mappings_subfolder(package.name) == expected
    assert bool(caught) == (expected != "os-v2")


def test_build_client_reuses_invenio_db_engine() -> None:
    """One connection pool per process when search uses the application DB."""
    from invenio_db import InvenioDB, db

    app = _search_app(SQLALCHEMY_DATABASE_URI="postgresql+psycopg2://u:p@h/records")
    InvenioDB(app)
    client = app.extensions["invenio-search"]._client_builder()
    with app.app_context():
        assert client.engine is db.engine


def test_build_client_separate_search_database() -> None:
    from invenio_db import InvenioDB, db

    app = _search_app(
        SQLALCHEMY_DATABASE_URI="postgresql+psycopg2://u:p@h/records",
        SEARCH_PARADEDB_DATABASE_URI="postgresql+psycopg2://u:p@h/search",
    )
    InvenioDB(app)
    client = app.extensions["invenio-search"]._client_builder()
    with app.app_context():
        assert client.engine is not db.engine
    assert client.engine.url.database == "search"


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (
            {
                "RDM_SORT_OPTIONS": {
                    "bestmatch": {"fields": ["_score"]},
                    "newest": {"fields": ["-created"]},
                    "oldest": {"fields": ["created"]},
                    "version": {"fields": ["-versions.index"]},
                },
                "COMMUNITIES_SORT_OPTIONS": {"newest": {"fields": ["-created"]}},
                "OTHER": {"newest": {"fields": ["-ignored"]}},
            },
            ["-created", "created", "-versions.index"],
        ),
        (
            {
                "RDM_SORT_OPTIONS": {"x": {"fields": ["-created"]}},
                "SEARCH_PARADEDB_SORT_FIELDS": ["title.sort"],
            },
            ["title.sort"],
        ),
        ({"RDM_SORT_OPTIONS": {"x": {"fields": ["-created"]}}}, ["-created"]),
    ],
)
def test_sort_fields_from_config(config: dict, expected: list[str]) -> None:
    app = _search_app(SQLALCHEMY_DATABASE_URI="postgresql+psycopg2://u:p@h/r", **config)
    assert app.extensions["invenio-search"].client.sort_fields == expected


def test_fallback_policy_from_config() -> None:
    app = _search_app(
        SQLALCHEMY_DATABASE_URI="postgresql+psycopg2://u:p@h/r",
        SEARCH_PARADEDB_FALLBACK="error",
        SEARCH_PARADEDB_FALLBACK_MAX_ROWS=500,
    )
    policy = app.extensions["invenio-search"].client.fallback
    assert (policy.mode, policy.max_rows, policy.timeout_ms) == ("error", 500, 10_000)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_forked_process_gets_its_own_connections() -> None:
    """Celery forks its workers: a child must not reuse the parent's pooled
    connection (shared TLS sockets fail with "bad record mac")."""
    uri = os.environ.get("PARADEDB_TEST_URI")
    if not uri:
        pytest.skip("PARADEDB_TEST_URI not set")
    # libpq's GSS negotiation hangs in a child forked on macOS
    engine = shared_engine(uri + ("&" if "?" in uri else "?") + "gssencmode=disable")
    backend_pid = text("SELECT pg_backend_pid()")
    with engine.connect() as conn:
        parent = conn.execute(backend_pid).scalar_one()  # now pooled
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:  # the child
        signal.alarm(20)  # never leave a hanging child behind
        try:
            with engine.connect() as conn:
                os.write(write, str(conn.execute(backend_pid).scalar_one()).encode())
        finally:
            os._exit(0)
    os.close(write)
    os.waitpid(pid, 0)
    child = int(os.read(read, 32) or 0)
    os.close(read)
    assert child and child != parent
    with engine.connect() as conn:  # the parent's connection still works
        assert conn.execute(backend_pid).scalar_one() == parent
