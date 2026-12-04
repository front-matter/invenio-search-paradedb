"""Flask extension for invenio-search-paradedb."""

from flask import Flask

from . import config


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
