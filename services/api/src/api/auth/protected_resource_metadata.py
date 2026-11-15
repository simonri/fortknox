"""RFC 9728 Protected Resource Metadata for the MCP endpoint (port of src/lib/auth/protected-resource-metadata.ts).

Accounted ran its own OAuth server, so the document named the app itself as the authorization server and reflected
the (allowlisted) request host into both URLs. Fortknox's MCP OAuth is Auth0 DCR (PLAN 4.4): the authorization
server is the Auth0 tenant and the resource is `MCP_RESOURCE_URL`, the one address the MCP transport accepts, so there
is no host to reflect (DECISIONS 2026-11-16). What stays exactly as Accounted had it is the shape, the advertised
`mcp` scope and the `tool_namespace=accounted` reflection: on an exact match the fixed literal is set, the inbound
value is never echoed.

The mcp module serves the document at its locations (`/.well-known/oauth-protected-resource`, the RFC 9728 §3.1
path-based form and the endpoint-appended form).
"""

from typing import TypedDict
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from api.settings import settings

# `accounted` is the COMPLETE allow-list of reflectable namespaces. Do not loosen this to a broader match without
# re-checking every downstream consumer that parses `resource`.
_REFLECTED_NAMESPACE = "accounted"


class ProtectedResourceMetadata(TypedDict):
  resource: str
  authorization_servers: list[str]
  scopes_supported: list[str]


def mcp_resource_path() -> str:
  """Path of the one protected resource this server advertises: the MCP endpoint (Accounted's MCP_RESOURCE_PATH)."""
  return urlsplit(settings.MCP_RESOURCE_URL).path


def _first_query_value(url: str, name: str) -> str | None:
  """`new URL(url).searchParams.get(name)`: the first value, form-decoded, or None."""
  for key, value in parse_qsl(urlsplit(url).query, keep_blank_values=True):
    if key == name:
      return value
  return None


def _with_query_param(url: str, name: str, value: str) -> str:
  """`url.searchParams.set(name, value)`: replaces every existing `name` with one pair appended in its first place."""
  parts = urlsplit(url)
  pairs = parse_qsl(parts.query, keep_blank_values=True)
  out: list[tuple[str, str]] = []
  placed = False
  for key, existing in pairs:
    if key != name:
      out.append((key, existing))
    elif not placed:
      out.append((name, value))
      placed = True
  if not placed:
    out.append((name, value))
  return urlunsplit(parts._replace(query=urlencode(out)))


def build_protected_resource_metadata(request_url: str) -> ProtectedResourceMetadata:
  """The metadata document for a request to `request_url` (the full URL, query included)."""
  resource = settings.MCP_RESOURCE_URL
  if _first_query_value(request_url, "tool_namespace") == _REFLECTED_NAMESPACE:
    resource = _with_query_param(resource, "tool_namespace", _REFLECTED_NAMESPACE)
  return {
    "resource": resource,
    "authorization_servers": [f"https://{settings.AUTH0_DOMAIN}/"],
    "scopes_supported": ["mcp"],
  }
