"""Request-scoped dependencies for the HTTP layer.

Boundary: pulling process-wide resources off the application state and into route
signatures. Holds no resources of its own -- the engine is created and disposed by the
lifespan in `app.main`, because a dependency that built one would build it per request.
"""

from typing import Annotated

from fastapi import Depends, Request

from app.core.exceptions import ConfigurationError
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
