"""Request-scoped dependencies for the HTTP layer.

Boundary: pulling process-wide resources off the application state and into route
signatures. Holds no resources of its own -- the engine is created and disposed by the
lifespan in `app.main`, because a dependency that built one would build it per request.
"""

from typing import Annotated

from fastapi import Depends, Request

from app.core.config import Settings
from app.core.exceptions import ConfigurationError
from app.core.redaction import Redactor
from app.db.session import Database


def get_database(request: Request) -> Database:
    """The engine this process owns.

    Absent only if the app was assembled without a lifespan, which is a wiring mistake
    rather than a runtime condition, so it is reported as one instead of surfacing as an
    `AttributeError` from inside a route.
    """
    database: Database | None = getattr(request.app.state, "database", None)
    if database is None:
        raise ConfigurationError("the application was created without a database")
    return database


DatabaseDep = Annotated[Database, Depends(get_database)]
"""The database, as a route annotates it."""


def get_app_settings(request: Request) -> Settings:
    """The settings this application was built with.

    Read from the application rather than from the process-wide cache, so an app built with
    explicit settings cannot have its routes quietly served by different ones. The factory is
    then the single place configuration enters, and the lifespan and the routes are certain
    to agree.
    """
    settings: Settings | None = getattr(request.app.state, "settings", None)
    if settings is None:
        raise ConfigurationError("the application was created without settings")
    return settings


def get_redactor(request: Request) -> Redactor:
    """The redactor configured when logging was set up.

    Shared with the logging handlers rather than built per request, so a secret registered
    at startup is scrubbed from audit rows and log lines alike.
    """
    redactor: Redactor | None = getattr(request.app.state, "redactor", None)
    if redactor is None:
        raise ConfigurationError("the application was created without a redactor")
    return redactor


SettingsDep = Annotated[Settings, Depends(get_app_settings)]
"""The settings, as a route annotates it."""

RedactorDep = Annotated[Redactor, Depends(get_redactor)]
"""The redactor, as a route annotates it."""
