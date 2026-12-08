"""Fail closed on a configured outbound base URL that is not https (port of lib/http/require-https.ts,
platform.api.10).

Integration base URLs come from settings so an operator can point a client at a provider's test or production host.
The requests built on them carry credentials and filings, so an http:// value would send all of that in plaintext.
This raises instead, and never upgrades the scheme silently: a typo should be loud, not quietly rewritten.

Call it where the request URL is built, not at import, so a bad setting fails that request and never an unrelated
import. The one plaintext exception is a loopback mock (exactly localhost or 127.0.0.1) while the environment is
testing or development (Accounted's NODE_ENV test or development); production refuses it.

Returns the input unchanged so it can wrap the value inline.
"""

from api.common.whatwg_url import url_hostname, url_protocol
from api.settings import Environment, settings


def require_https_url(raw: str, name: str) -> str:
  protocol = url_protocol(raw)
  if protocol is None:
    # The value itself stays out of the message: a URL can carry userinfo.
    raise ValueError(f"{name} is not a valid URL")
  if protocol == "https:":
    return raw
  if protocol == "http:" and _is_loopback(url_hostname(raw)) and _is_test_or_development():
    return raw
  raise ValueError(
    f"{name} must be https: credentials ride in these requests "
    "(http is accepted only for localhost or 127.0.0.1 when NODE_ENV is test or development)"
  )


def _is_loopback(hostname: str | None) -> bool:
  return hostname in ("localhost", "127.0.0.1")


def _is_test_or_development() -> bool:
  return settings.ENV in (Environment.testing, Environment.development)
