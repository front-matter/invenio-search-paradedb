"""DDL for the catalog and the per-index tables.

Identifiers are always quoted with :func:`quote_ident`; values are always
bound parameters. The only other text interpolated into DDL are tokenizer
casts, whose parts :class:`~invenio_search_paradedb.analysis.Tokenizer`
validates.
"""

import hashlib

from .analysis import Tokenizer

PG_MAX_IDENTIFIER = 63

INDICES_TABLE = "_indices"
ALIASES_TABLE = "_aliases"
TEMPLATES_TABLE = "_templates"
SCROLLS_TABLE = "_scrolls"
META_TABLE = "_meta"

# Serialises catalog DDL across processes (pg_advisory_xact_lock key).
CATALOG_LOCK_KEY = 0x5EA2C4  # "search"


def quote_ident(name: str) -> str:
    """Quote a PostgreSQL identifier."""
    if "\x00" in name:
        raise ValueError("identifier contains NUL")
    return '"' + name.replace('"', '""') + '"'


def pg_name(base: str, suffix: str = "") -> str:
    """Return ``base + suffix``, shortened with a hash to fit 63 bytes."""
    name = base + suffix
    if len(name.encode()) <= PG_MAX_IDENTIFIER:
        return name
    digest = hashlib.sha1(base.encode()).hexdigest()[:10]
    keep = PG_MAX_IDENTIFIER - len(suffix.encode()) - len(digest) - 1
    head = base.encode()[:keep].decode(errors="ignore")
    return f"{head}_{digest}{suffix}"


def catalog_ddl(schema: str) -> list[str]:
    """Statements that create the schema and catalog tables if missing."""
    s = quote_ident(schema)
    indices = f"{s}.{quote_ident(INDICES_TABLE)}"
    return [
        f"CREATE SCHEMA IF NOT EXISTS {s}",
        f"""CREATE TABLE IF NOT EXISTS {indices} (
            name text PRIMARY KEY,
            table_name text NOT NULL UNIQUE,
            uuid uuid NOT NULL,
            mappings jsonb NOT NULL,
            settings jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        )""",
        f"""CREATE TABLE IF NOT EXISTS {s}.{quote_ident(ALIASES_TABLE)} (
            alias text NOT NULL,
            index_name text NOT NULL REFERENCES {indices} (name) ON DELETE CASCADE,
            is_write_index boolean,
            filter jsonb,
            PRIMARY KEY (alias, index_name)
        )""",
        f"""CREATE TABLE IF NOT EXISTS {s}.{quote_ident(TEMPLATES_TABLE)} (
            kind text NOT NULL CHECK (kind IN ('legacy', 'index', 'component')),
            name text NOT NULL,
            body jsonb NOT NULL,
            PRIMARY KEY (kind, name)
        )""",
        f"""CREATE TABLE IF NOT EXISTS {s}.{quote_ident(SCROLLS_TABLE)} (
            id text PRIMARY KEY,
            state jsonb NOT NULL,
            expires_at timestamptz NOT NULL
        )""",
        # Version of the catalog (indices and aliases), for process caches.
        f"""CREATE TABLE IF NOT EXISTS {s}.{quote_ident(META_TABLE)} (
            id int PRIMARY KEY,
            version bigint NOT NULL
        )""",
        f"INSERT INTO {s}.{quote_ident(META_TABLE)} VALUES (1, 0) "
        "ON CONFLICT (id) DO NOTHING",
    ]


def create_table_ddl(
    schema: str,
    table: str,
    columns: dict[str, Tokenizer],
    sort_columns: dict[str, str] | None = None,
) -> list[str]:
    """Statements that create an index's table and its BM25 index.

    :param columns: Projection columns (``jsonb``) and their tokenizers.
    :param sort_columns: Sort columns and their SQL types.
    """
    qualified = f"{quote_ident(schema)}.{quote_ident(table)}"
    typed = {**{c: "jsonb" for c in columns}, **(sort_columns or {})}
    projection = ",\n".join(f"{quote_ident(c)} {t}" for c, t in typed.items())
    sequence = seq_name(schema, table)
    return [
        # _seq_no increases with every write, per index (OpenSearch: per
        # shard); equal-score hits are returned in this order
        f"CREATE SEQUENCE {sequence}",
        f"""CREATE TABLE {qualified} (
            id text PRIMARY KEY,
            version bigint,
            seq_no bigint NOT NULL DEFAULT nextval('{sequence}'),
            doc jsonb NOT NULL,
            {projection}
        )""",
        bm25_index_ddl(schema, table, columns, sort_columns),
    ]


def bm25_index_ddl(
    schema: str,
    table: str,
    columns: dict[str, Tokenizer],
    sort_columns: dict[str, str] | None = None,
) -> str:
    """``CREATE INDEX … USING bm25`` over the projection and sort columns.

    ``seq_no`` and the sort columns are fast fields, so ParadeDB can return
    the top hits of sorted searches from the index (ties by ``seq_no``).
    """
    exprs = [f"({quote_ident(c)}::{tok.cast_sql()})" for c, tok in columns.items()]
    exprs.append("seq_no")
    for column, sql_type in (sort_columns or {}).items():
        exprs.append(
            f"({quote_ident(column)}::pdb.literal)"
            if sql_type == "text"
            else quote_ident(column)
        )
    return (
        f"CREATE INDEX {quote_ident(pg_name(table, '_bm25'))} "
        f"ON {quote_ident(schema)}.{quote_ident(table)} "
        # The key field is indexed verbatim: ids like "abcd-1234" must match
        # `ids`/`_id` queries as a whole, not as words.
        f"USING bm25 ((id::pdb.literal), {', '.join(exprs)})"
    )


def drop_bm25_index_ddl(schema: str, table: str) -> str:
    """Drop an index's BM25 index."""
    return (
        f"DROP INDEX IF EXISTS {quote_ident(schema)}."
        f"{quote_ident(pg_name(table, '_bm25'))}"
    )


def add_columns_ddl(schema: str, table: str, columns: dict[str, str]) -> str:
    """Add projection or sort columns (name: SQL type) to an index's table."""
    adds = ", ".join(f"ADD COLUMN {quote_ident(c)} {t}" for c, t in columns.items())
    return f"ALTER TABLE {quote_ident(schema)}.{quote_ident(table)} {adds}"


def seq_name(schema: str, table: str) -> str:
    """Quoted name of an index's ``_seq_no`` sequence."""
    return f"{quote_ident(schema)}.{quote_ident(pg_name(table, '_seq'))}"


def drop_table_ddl(schema: str, table: str) -> str:
    """Drop an index's table (and its BM25 index)."""
    return f"DROP TABLE IF EXISTS {quote_ident(schema)}.{quote_ident(table)}"


def drop_seq_ddl(schema: str, table: str) -> str:
    """Drop an index's ``_seq_no`` sequence."""
    return f"DROP SEQUENCE IF EXISTS {seq_name(schema, table)}"
