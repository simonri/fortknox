"""Support recipient, server-side only (port of lib/support.ts). Used by the support contact route; never exposed
to the client.

Resolved on every call: FORTKNOX_SUPPORT_RECIPIENT_EMAIL (Accounted's SUPPORT_RECIPIENT_EMAIL), else the branding's
support address.
"""

from api.companies import service as companies_service
from api.settings import settings


def get_support_recipient_email() -> str:
  return settings.SUPPORT_RECIPIENT_EMAIL or companies_service.get_branding().support_email
