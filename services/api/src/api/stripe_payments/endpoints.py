"""The stripe_payments routes. Importing the route files registers them on the module's one router."""

from api.stripe_payments import callback  # noqa: F401 - registers the routes on `router`
from api.stripe_payments.router import router

__all__ = ["router"]
