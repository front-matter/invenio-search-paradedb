import json
import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from flask import Flask
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from invenio_search_paradedb import InvenioSearchParadeDB
from invenio_search_paradedb.client import ParadeDBClient
from invenio_search_paradedb.ddl import quote_ident

V14 = Path(__file__).parent / "fixtures" / "v14"


def v14_files(kind: str | None = None) -> list[Path]:
    """The InvenioRDM v14 mapping/template fixtures."""
    pattern = f"*/{kind}/**/*.json" if kind else "**/*.json"
    return sorted(V14.glob(pattern))


def v14_body(path: Path) -> dict:
    """Index body (mappings and settings) of a mapping or template file."""
    data = json.loads(path.read_text())
    return data.get("template", data)


@pytest.fixture
def app() -> Flask:
    app = Flask("testapp")
    InvenioSearchParadeDB(app)
    return app


@pytest.fixture(scope="session")
def paradedb_engine() -> Iterator[Engine]:
    """Engine for a live ParadeDB, e.g. from ``docker compose up -d``."""
    uri = os.environ.get("PARADEDB_TEST_URI")
    if not uri:
        pytest.skip("PARADEDB_TEST_URI not set")
    engine = create_engine(uri)
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_search"))
    yield engine
    engine.dispose()


@pytest.fixture
def paradedb_conn(paradedb_engine: Engine):
    with paradedb_engine.begin() as conn:
        yield conn


@pytest.fixture
def schema(paradedb_engine: Engine) -> Iterator[str]:
    """A throwaway schema, dropped after the test."""
    name = f"search_test_{uuid.uuid4().hex[:12]}"
    yield name
    with paradedb_engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {quote_ident(name)} CASCADE"))


@pytest.fixture
def client(paradedb_engine: Engine, schema: str) -> ParadeDBClient:
    """A ParadeDB client facade working in a throwaway schema."""
    return ParadeDBClient(paradedb_engine, schema)
