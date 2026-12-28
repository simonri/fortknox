"""The corporate routes. Importing the route files registers them on the module's one router."""

from api.corporate import register_endpoints  # noqa: F401 - registers the aktiebok, roles and verkliga huvudmän routes
from api.corporate.capital import endpoints as capital_endpoints  # noqa: F401 - registers the capital event routes
from api.corporate.commitments import endpoints as commitments_endpoints  # noqa: F401 - registers the commitments routes
from api.corporate.formation import endpoints as formation_endpoints  # noqa: F401 - registers the formation routes
from api.corporate.meetings import endpoints as meetings_endpoints  # noqa: F401 - registers the meeting routes
from api.corporate.owner_tax import endpoints as owner_tax_endpoints  # noqa: F401 - registers the owner tax routes
from api.corporate.router import router

__all__ = ["router"]
