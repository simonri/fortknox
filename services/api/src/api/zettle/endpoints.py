"""The zettle routes. Importing the route files registers them on the module's one router."""

from api.zettle import callback  # noqa: F401 - registers the routes on `router`
from api.zettle.router import router

__all__ = ["router"]
