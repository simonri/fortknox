"""The woocommerce routes. Importing the route files registers them on the module's one router."""

from api.woocommerce import callback, return_leg  # noqa: F401 - registers the routes on `router`
from api.woocommerce.router import router

__all__ = ["router"]
