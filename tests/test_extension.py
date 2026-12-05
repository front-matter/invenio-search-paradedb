import pytest

from invenio_search_paradedb.exceptions import ExtensionNotInstalledError
from invenio_search_paradedb.extension import ensure_extension, parse_version


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("0.25.2", (0, 25, 2)),
        ("0.26.0-rc1", (0, 26, 0)),
        ("1.0", (1, 0)),
        ("dev", ()),
    ],
)
def test_parse_version(version: str, expected: tuple[int, ...]) -> None:
    assert parse_version(version) == expected


@pytest.mark.paradedb
def test_ensure_extension_live(paradedb_conn) -> None:
    version = ensure_extension(paradedb_conn, "0.27.1", create=True)
    assert parse_version(version) >= (0, 27, 1)


@pytest.mark.paradedb
def test_ensure_extension_too_old(paradedb_conn) -> None:
    with pytest.raises(ExtensionNotInstalledError):
        ensure_extension(paradedb_conn, "999.0.0", create=True)
