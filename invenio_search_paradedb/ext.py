"""Flask extension for invenio-search-paradedb."""

from flask import Flask
from sqlalchemy.exc import SQLAlchemyError

from . import config
from ._logging import get_logger
from .exceptions import ConfigurationError
from .extension import update_extension

log = get_logger()


class InvenioSearchParadeDB:
    """Register ParadeDB search backend configuration with the application."""

    def __init__(self, app: Flask | None = None) -> None:
        """Initialise the extension, optionally binding it to ``app``."""
        if app is not None:
            self.init_app(app)

    def init_app(self, app: Flask) -> None:
        """Flask application initialisation."""
        self.init_config(app)
        app.extensions["invenio-search-paradedb"] = self

    @staticmethod
    def init_config(app: Flask) -> None:
        """Set default configuration values without overriding user settings."""
        for key in dir(config):
            if key.startswith("SEARCH_PARADEDB_"):
                app.config.setdefault(key, getattr(config, key))


def finalize_app(app: Flask) -> None:
    """Update ``pg_search`` at startup if ``SEARCH_PARADEDB_UPDATE_EXTENSION``.

    Registered for ``invenio_base.finalize_app`` and
    ``invenio_base.api_finalize_app``, which run in every process (web,
    Celery, CLI) once all extensions are initialised.
    """
    if not app.config.get("SEARCH_PARADEDB_UPDATE_EXTENSION"):
        return
    if app.config.get("SEARCH_BACKEND") != "paradedb":
        return
    try:
        engine = app.extensions["invenio-search"].client.engine
        with engine.begin() as conn:
            update_extension(conn)
    except (KeyError, SQLAlchemyError, ConfigurationError) as exc:
        log.warning("pg_search extension not updated", error=str(exc))
