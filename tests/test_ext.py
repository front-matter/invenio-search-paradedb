from flask import Flask

from invenio_search_paradedb import InvenioSearchParadeDB, __version__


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
