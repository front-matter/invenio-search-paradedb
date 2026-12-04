import logging
import sys

import pytest

from invenio_search_paradedb._logging import StdlibLogger, get_logger


def test_without_structlog(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setitem(sys.modules, "structlog", None)  # import fails
    log = get_logger()
    assert isinstance(log, StdlibLogger)
    with caplog.at_level(logging.DEBUG, logger="invenio_search_paradedb"):
        log.info("index created", index="rec", columns=["f_kw"])
        log.bind(schema="search").debug("catalog ready")
        log.warning("plain")
    assert caplog.messages == [
        "index created index='rec' columns=['f_kw']",
        "catalog ready schema='search'",
        "plain",
    ]
    assert caplog.records[0].name == "invenio_search_paradedb"


def test_disabled_levels_are_skipped(caplog: pytest.LogCaptureFixture) -> None:
    log = StdlibLogger(logging.getLogger("invenio_search_paradedb.test"))
    with caplog.at_level(logging.WARNING, logger="invenio_search_paradedb.test"):
        log.debug("hidden", x=1)
        log.error("shown")
    assert caplog.messages == ["shown"]


def test_with_structlog() -> None:
    structlog = pytest.importorskip("structlog")
    log = get_logger()
    assert not isinstance(log, StdlibLogger)
    assert log._context == {"service": "invenio-search-paradedb"}
    assert structlog
