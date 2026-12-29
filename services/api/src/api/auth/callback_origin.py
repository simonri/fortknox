"""The origin of the OAuth redirect URIs (port of src/lib/auth/callback-origin.ts, ported early by import_export.api.05
part 1)."""

from api.common.whatwg_url import url_origin
from api.settings import settings


def resolve_callback_origin(request_origin: str) -> str:
  """The deployment's own address, as a bare origin: both legs of a flow must send the same redirect_uri, and an old
  domain or a preview host would build one the provider does not know. Without a usable address, the request's origin."""
  origin = url_origin(settings.FRONTEND_BASE_URL.strip())
  return origin if origin and origin.startswith(("http://", "https://")) else request_origin
