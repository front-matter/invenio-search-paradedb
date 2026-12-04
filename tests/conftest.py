import os

import pytest
from flask import Flask
from sqlalchemy import create_engine

from invenio_search_paradedb import InvenioSearchParadeDB


@pytest.fixture
def app() -> Flask:
    app = Flask("testapp")
    InvenioSearchParadeDB(app)
    return app


@pytest.fixture
def paradedb_conn():
    """Connection to a live ParadeDB, e.g. from ``docker compose up -d``."""
    uri = os.environ.get("PARADEDB_TEST_URI")
    if not uri:
        pytest.skip("PARADEDB_TEST_URI not set")
    engine = create_engine(uri)
    with engine.begin() as conn:
        yield conn
    engine.dispose()
