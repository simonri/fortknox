"""Björn Lundén activation via Lundify's redirect flow (port of src/lib/providers/bjornlunden/activation.ts, ported
early by import_export.api.02).

The user goes to Lundify with our integration activation key, picks the company and accepts the scopes, and Lundify
sends them back to our callback with the company's User-Key as `publicKey` and our opaque state as `extra`, so the
GUID never has to be pasted. BL issues the key once per service provider; it is not a credential (it sits in a URL the
customer's browser visits), and an install without one keeps the manual User-Key field only.
"""

from urllib.parse import quote

from api.auth.proxy import _form_encode
from api.common.js_error import js_trim
from api.settings import settings

LUNDIFY_ACTIVATION_BASE_URL = "https://lundify.com/activate-integration"


def get_bjorn_lunden_activation_key() -> str | None:
  return js_trim(settings.BJORN_LUNDEN_ACTIVATION_KEY) or None


def _segment(value: str) -> str:
  """encodeURIComponent."""
  return quote(value, safe="-_.!~*'()")


def build_lundify_activation_url(activation_key: str, redirect_url: str, state: str) -> str:
  """`redirect_url` is one percent-encoded path segment, as BL's `{encodedRedirectUrl}` asks; `state` comes back
  untouched as `extra`."""
  return f"{LUNDIFY_ACTIVATION_BASE_URL}/{_segment(activation_key)}/{_segment(redirect_url)}?extra={_form_encode(state)}"
