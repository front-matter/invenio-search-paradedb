"""``invenio paradedb`` commands against a live ParadeDB."""

import os
import uuid
from collections.abc import Iterator

import click
import pytest
from flask import Flask
from invenio_search import InvenioSearch
from sqlalchemy import text
from test_search import BODY

from invenio_search_paradedb import InvenioSearchParadeDB
from invenio_search_paradedb.cli import missing_ids, paradedb
from invenio_search_paradedb.client import ParadeDBClient
from invenio_search_paradedb.ddl import quote_ident

pytestmark = pytest.mark.paradedb


def _app(**config: object) -> Flask:
    app = Flask("testapp")
    app.config.update(TESTING=True, **config)
    InvenioSearchParadeDB(app)
    InvenioSearch(app, entry_point_group_mappings=None)
    return app


@pytest.fixture
def app() -> Iterator[Flask]:
    uri = os.environ.get("PARADEDB_TEST_URI")
    if not uri:
        pytest.skip("PARADEDB_TEST_URI not set")
    schema = f"search_test_{uuid.uuid4().hex[:12]}"
    app = _app(
        SEARCH_BACKEND="paradedb",
        SEARCH_PARADEDB_DATABASE_URI=uri,
        SEARCH_PARADEDB_SCHEMA=schema,
    )
    yield app
    engine = app.extensions["invenio-search"].client.engine
    with engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {quote_ident(schema)} CASCADE"))
    engine.dispose()


@pytest.fixture
def client(app: Flask) -> ParadeDBClient:
    """The app's client with an index rec-v1 (alias rec, 2 documents) and an
    empty index other."""
    client = app.extensions["invenio-search"].client
    client.indices.create(index="rec-v1", body=BODY)
    client.indices.put_alias(index="rec-v1", name="rec")
    client.index(index="rec", id="a", body={"type": "article"})
    client.index(index="rec", id="b", body={"type": "book"}, refresh=True)
    client.indices.create(index="other", body=BODY)
    return client


def run(app: Flask, *args: str) -> click.testing.Result:
    return app.test_cli_runner().invoke(paradedb, list(args))


def test_status(app: Flask, client: ParadeDBClient) -> None:
    result = run(app, "status")
    assert result.exit_code == 0, result.output
    assert "pg_search in the database: 0.27" in result.output
    assert "pg_search on the server:   0.27" in result.output
    lines = result.output.splitlines()
    rec = next(line for line in lines if line.startswith("rec-v1"))
    assert rec.split()[1] == "2"  # documents
    assert "  aliases: rec" in lines
    assert not any(line.startswith("other") for line in lines)
    with_empty = run(app, "status", "--all").output.splitlines()
    assert any(line.startswith("other") for line in with_empty)


def test_update_extension_when_up_to_date(app: Flask, client: ParadeDBClient) -> None:
    result = run(app, "update-extension")
    assert result.exit_code == 0, result.output
    assert "is up to date" in result.output


def test_sort_fields(app: Flask, client: ParadeDBClient) -> None:
    result = run(app, "sort-fields", "rec-v1", "--field", "-views", "--field", "views")
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "rec-v1: -views, views"
    settings = client.indices.get_settings(index="rec-v1")["rec-v1"]["settings"]
    assert settings["index"]["paradedb"]["sort_fields"] == ["-views", "views"]
    # the documents are still found, sorted from the new columns
    hits = client.search(index="rec", body={"sort": [{"views": "desc"}]})["hits"]
    assert hits["total"]["value"] == 2


def test_missing_ids(client: ParadeDBClient) -> None:
    assert missing_ids(client, "rec", ["a", "b", "c"]) == ["c"]
    assert missing_ids(client, "rec-v1", ["c", "a"]) == ["c"]
    with pytest.raises(click.ClickException, match="No search index or alias"):
        missing_ids(client, "nothing", ["a"])


def test_missing_needs_invenio_records_resources(
    app: Flask, client: ParadeDBClient
) -> None:
    pytest.importorskip("invenio_db")
    if __import__("importlib").util.find_spec("invenio_records_resources"):
        pytest.skip("invenio-records-resources is installed")
    result = run(app, "missing", "records")
    assert result.exit_code == 1
    assert "Needs invenio_records_resources" in result.output


def test_commands_need_the_paradedb_backend() -> None:
    app = _app(SEARCH_BACKEND="opensearch")
    result = run(app, "status")
    assert result.exit_code == 1
    assert "The search backend is not ParadeDB" in result.output
