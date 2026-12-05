import uuid
from collections.abc import Iterator

import pytest
from flask import Flask
from invenio_search import InvenioSearch
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Engine

from invenio_search_paradedb import InvenioSearchParadeDB, __version__
from invenio_search_paradedb.ext import finalize_app
from invenio_search_paradedb.extension import (
    available_version,
    installed_version,
    update_extension,
)


def test_version() -> None:
    assert __version__


def test_init_registers_extension_and_defaults(app: Flask) -> None:
    assert "invenio-search-paradedb" in app.extensions
    assert app.config["SEARCH_PARADEDB_SCHEMA"] == "search"
    assert app.config["SEARCH_PARADEDB_DATABASE_URI"] is None


def test_init_does_not_override_user_config() -> None:
    app = Flask("testapp")
    app.config["SEARCH_PARADEDB_SCHEMA"] = "custom"
    InvenioSearchParadeDB(app)
    assert app.config["SEARCH_PARADEDB_SCHEMA"] == "custom"


def _search_app(**config: object) -> Flask:
    app = Flask("testapp")
    app.config.update(TESTING=True, SEARCH_BACKEND="paradedb", **config)
    InvenioSearchParadeDB(app)
    InvenioSearch(app, entry_point_group_mappings=None)
    return app


@pytest.fixture
def outdated_db(paradedb_engine: Engine) -> Iterator[URL]:
    """A scratch database whose pg_search is recorded one release behind.

    The server only ships the current version's install script, so the
    older version is simulated; the real upgrade script still runs.
    """
    name = f"pgs_update_{uuid.uuid4().hex[:8]}"
    admin = paradedb_engine.execution_options(isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f"CREATE DATABASE {name}"))
    url = paradedb_engine.url.set(database=name)
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_search"))
        current = installed_version(conn)
        previous = conn.execute(
            text(
                "SELECT source FROM pg_extension_update_paths('pg_search')"
                " WHERE target = :v AND path = source || '--' || target"
            ),
            {"v": current},
        ).scalar_one_or_none()
        if previous is None:
            pytest.skip(f"no upgrade script to pg_search {current}")
        conn.execute(
            text("UPDATE pg_extension SET extversion = :v WHERE extname = 'pg_search'"),
            {"v": previous},
        )
    engine.dispose()
    yield url
    with admin.connect() as conn:
        conn.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))


def _version(url: URL) -> str | None:
    engine = create_engine(url)
    with engine.connect() as conn:
        version = installed_version(conn)
    engine.dispose()
    return version


@pytest.mark.paradedb
def test_finalize_app_updates_extension(outdated_db: URL) -> None:
    uri = outdated_db.render_as_string(hide_password=False)
    before = _version(outdated_db)
    app = _search_app(
        SEARCH_PARADEDB_DATABASE_URI=uri, SEARCH_PARADEDB_UPDATE_EXTENSION=True
    )
    with app.app_context():
        finalize_app(app)
        engine = app.extensions["invenio-search"].client.engine
        with engine.connect() as conn:
            available = available_version(conn)
            assert update_extension(conn) is None  # now up to date
    engine.dispose()
    assert _version(outdated_db) == available != before


@pytest.mark.paradedb
@pytest.mark.parametrize(
    "config",
    [{}, {"SEARCH_PARADEDB_UPDATE_EXTENSION": True, "SEARCH_BACKEND": "opensearch"}],
)
def test_finalize_app_opt_in(outdated_db: URL, config: dict) -> None:
    before = _version(outdated_db)
    uri = outdated_db.render_as_string(hide_password=False)
    app = _search_app(SEARCH_PARADEDB_DATABASE_URI=uri)
    app.config.update(config)
    with app.app_context():
        finalize_app(app)
    assert _version(outdated_db) == before


def test_finalize_app_survives_unreachable_database() -> None:
    app = _search_app(
        SEARCH_PARADEDB_DATABASE_URI="postgresql+psycopg2://u:p@127.0.0.1:1/x",
        SEARCH_PARADEDB_UPDATE_EXTENSION=True,
    )
    with app.app_context():
        finalize_app(app)  # logs a warning, doesn't stop the app
