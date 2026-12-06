"""``invenio paradedb``: commands for the ParadeDB search backend.

The ``invenio index`` commands of invenio-search (``init``, ``destroy``,
``check``, ``create``, ``delete``, ``list``) work with ParadeDB as with
OpenSearch. These add what only ParadeDB has: the ``pg_search`` versions, the
index tables and their segments, sort columns, and a comparison of records
with their search index.
"""

from collections.abc import Iterable
from typing import Any

import click
from flask import current_app
from flask.cli import with_appcontext
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .backend import sort_option_fields
from .client import ParadeDBClient
from .ddl import quote_ident
from .extension import available_version, installed_version, update_extension


def _client() -> ParadeDBClient:
    """The application's search client, if it is ParadeDB's."""
    from invenio_search.proxies import current_search_client

    client = current_search_client._get_current_object()
    if not isinstance(client, ParadeDBClient):
        raise click.ClickException(
            "The search backend is not ParadeDB (SEARCH_BACKEND = 'paradedb')."
        )
    return client


def _size(n: int | None) -> str:
    value = float(n or 0)
    for unit in ("B", "kB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return ""  # not reached


@click.group()
def paradedb() -> None:
    """ParadeDB search backend (invenio-search-paradedb)."""


@paradedb.command()
@click.option("--all", "show_all", is_flag=True, help="Include empty indices.")
@with_appcontext
def status(show_all: bool) -> None:
    """Show pg_search's versions and the search indices."""
    client = _client()
    schema = quote_ident(client.schema)
    with client.engine.connect() as conn:
        installed = installed_version(conn)
        available = available_version(conn)
        owner, can_update = conn.execute(
            text(
                "SELECT r.rolname, pg_has_role(current_user, e.extowner, 'USAGE') "
                "OR (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) "
                "FROM pg_extension e JOIN pg_roles r ON r.oid = e.extowner "
                "WHERE e.extname = 'pg_search'"
            )
        ).one_or_none() or (None, False)
        click.echo(f"pg_search in the database: {installed}")
        click.echo(f"pg_search on the server:   {available}")
        if installed and available and installed != available:
            hint = (
                "run 'invenio paradedb update-extension'"
                if can_update
                else f"the extension's owner ({owner}) must run "
                "ALTER EXTENSION pg_search UPDATE"
            )
            click.secho(f"The database's extension is older: {hint}.", fg="yellow")
        rows = conn.execute(
            text(
                f"SELECT i.name, i.table_name, "
                f"(SELECT string_agg(a.alias, ', ' ORDER BY a.alias) "
                f" FROM {schema}._aliases a WHERE a.index_name = i.name) AS aliases "
                f"FROM {schema}._indices i ORDER BY i.name"
            )
        ).all()
        click.echo(f"\n{'index':60} {'documents':>10} {'size':>9} {'segments':>8}")
        for name, table, aliases in rows:
            qualified = f"{schema}.{quote_ident(table)}"
            docs = conn.execute(text(f"SELECT count(*) FROM {qualified}")).scalar()
            if not docs and not show_all:
                continue
            size, segments = conn.execute(
                text(
                    "SELECT pg_relation_size(i.indexrelid), "
                    "(SELECT count(*) FROM pdb.index_segments(i.indexrelid)) "
                    "FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid "
                    "JOIN pg_am a ON a.oid = x.relam AND a.amname = 'bm25' "
                    "WHERE i.indrelid = CAST(:t AS regclass)"
                ),
                {"t": qualified},
            ).one_or_none() or (0, 0)
            click.echo(f"{name:60} {docs:>10,} {_size(size):>9} {segments:>8}")
            if aliases:
                click.echo(f"  aliases: {aliases}")


@paradedb.command("update-extension")
@with_appcontext
def update_extension_command() -> None:
    """Update pg_search in the database to the server's version."""
    client = _client()
    try:
        with client.engine.begin() as conn:
            previous = update_extension(conn)
            current = installed_version(conn)
    except SQLAlchemyError as exc:
        message = str(getattr(exc, "orig", exc)).splitlines()[0]
        raise click.ClickException(f"pg_search not updated: {message}") from exc
    if previous is None:
        click.echo(f"pg_search {current} is up to date.")
    else:
        click.secho(f"pg_search updated from {previous} to {current}.", fg="green")


@paradedb.command("sort-fields")
@click.argument("indices", nargs=-1)
@click.option(
    "--field",
    "fields",
    multiple=True,
    help="Sort field, e.g. -created (repeatable); default: the sort options' "
    "fields (SEARCH_PARADEDB_SORT_FIELDS).",
)
@with_appcontext
def sort_fields(indices: tuple[str, ...], fields: tuple[str, ...]) -> None:
    """Give existing indices typed sort columns (all indices by default).

    Each index is locked while its columns are filled from the stored
    documents (about 25 seconds per 40,000 documents).
    """
    client = _client()
    chosen = (
        list(fields) or client.sort_fields or sort_option_fields(current_app.config)
    )
    names = list(indices) or sorted(client.indices.get(index="*"))
    for name in names:
        client.indices.put_settings(
            index=name, body={"index.paradedb.sort_fields": chosen}
        )
        click.echo(f"{name}: {', '.join(chosen) or '(none)'}")


@paradedb.command("field-names")
@click.argument("indices", nargs=-1)
@click.option(
    "--field",
    "fields",
    multiple=True,
    help="Text field to list, e.g. metadata.funding.funder.name (repeatable); "
    "default: all text fields.",
)
@with_appcontext
def field_names_command(indices: tuple[str, ...], fields: tuple[str, ...]) -> None:
    """Let exists queries on text fields run in ParadeDB (existing indices).

    Documents list which text fields they have (index.paradedb.field_names),
    as new indices do by default. Only the documents that contain the newly
    listed fields are re-projected; each index is locked meanwhile.
    """
    client = _client()
    value: bool | list[str] = list(fields) or True
    names = list(indices) or sorted(client.indices.get(index="*"))
    for name in names:
        client.indices.put_settings(
            index=name, body={"index.paradedb.field_names": value}
        )
        click.echo(f"{name}: {', '.join(fields) or 'all text fields'}")


def missing_ids(client: ParadeDBClient, alias: str, ids: Iterable[str]) -> list[str]:
    """The ``ids`` without a document in any index behind ``alias``."""
    schema = quote_ident(client.schema)
    with client.engine.connect() as conn:
        tables = (
            conn.execute(
                text(
                    f"SELECT i.table_name FROM {schema}._indices i "
                    f"JOIN {schema}._aliases a ON a.index_name = i.name "
                    "WHERE a.alias = :alias "
                    f"UNION SELECT table_name FROM {schema}._indices "
                    "WHERE name = :alias"
                ),
                {"alias": alias},
            )
            .scalars()
            .all()
        )
        if not tables:
            raise click.ClickException(f"No search index or alias {alias}.")
        indexed: set[str] = set()
        for table in tables:
            indexed.update(
                conn.execute(
                    text(f"SELECT id FROM {schema}.{quote_ident(table)}")
                ).scalars()
            )
    return [i for i in ids if i not in indexed]


@paradedb.command()
@click.argument("service_id")
@click.option("--queue", is_flag=True, help="Queue the missing records.")
@click.option("--limit", type=int, help="Queue at most this many.")
@with_appcontext
def missing(service_id: str, queue: bool, limit: int | None) -> None:
    """Records of a service (e.g. records, communities) missing from search.

    Compares the service's records that are not deleted, as its
    ``rebuild_index`` would index them, with the documents of its search
    index. ``--queue`` sends the missing ones to the indexing queue; the
    Celery workers index them (at most INDEXER_MAX_BULK_CONSUMERS bulk tasks
    at a time).
    """
    try:
        from invenio_db import db
        from invenio_records_resources.proxies import current_service_registry
        from invenio_search.utils import prefix_index
    except ImportError as exc:  # InvenioRDM has them
        raise click.ClickException(f"Needs {exc.name}.") from exc
    try:
        service: Any = current_service_registry.get(service_id)
    except KeyError as exc:
        raise click.ClickException(f"No service {service_id}.") from exc
    model = service.record_cls.model_cls
    ids = [
        str(row.id)
        for row in db.session.query(model.id)
        .filter(model.is_deleted == False)  # noqa: E712 - SQL expression
        .yield_per(1000)
    ]
    alias = prefix_index(service.record_cls.index.search_alias)
    absent = missing_ids(_client(), alias, ids)
    click.echo(f"{len(absent):,} of {len(ids):,} records missing from {alias}")
    if queue and absent:
        chosen = absent[:limit] if limit else absent
        service.indexer.bulk_index(chosen)
        click.secho(f"Queued {len(chosen):,} records for indexing.", fg="green")
