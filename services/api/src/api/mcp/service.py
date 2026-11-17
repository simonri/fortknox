"""Stubs for the hosted-connector helpers (src/lib/connect/*, owned by mcp) that other modules call before mcp lands
(PLAN 4.10). Each raises PortStub until the mcp executor ports it."""

from typing import Any

from api.common.port_stub import PortStub


def bank_connector_mode(company_id: str | None = None) -> dict[str, str] | None:
  """src/lib/connect/instance/upstreams.ts bankConnectorMode: `{baseUrl, key}` of the hosted Accounted Connect bank
  proxy when this instance has no Enable Banking credentials of its own (or the company is a canary), else None."""
  raise PortStub("src/lib/connect/instance/upstreams.ts:bankConnectorMode")


def get_authorization_header() -> str:
  """src/lib/connect/upstreams/enable-banking-jwt.ts getAuthorizationHeader: `Bearer <RS256 JWT>` for the Enable
  Banking API, minted from the app id and private key and cached until shortly before it expires."""
  raise PortStub("src/lib/connect/upstreams/enable-banking-jwt.ts:getAuthorizationHeader")


__all__: Any = ["bank_connector_mode", "get_authorization_header"]
