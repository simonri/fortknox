"""build_protected_resource_metadata (src/lib/auth/protected-resource-metadata.ts). Accounted tested it through the
/.well-known route tests, which the mcp module ports with the routes; these pin the builder's own scenarios from them:
the default document, the exact `accounted` namespace reflection and the refusal to echo any other value."""

import pytest
from api.auth.protected_resource_metadata import build_protected_resource_metadata, mcp_resource_path
from api.settings import settings

MCP_URL = "https://api.fortknox.example/mcp"


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "MCP_RESOURCE_URL", MCP_URL)
  monkeypatch.setattr(settings, "AUTH0_DOMAIN", "fortknox.eu.auth0.com")


class TestProtectedResourceMetadata:
  def test_advertises_the_mcp_resource_and_auth0_by_default(self) -> None:
    body = build_protected_resource_metadata("https://api.fortknox.example/.well-known/oauth-protected-resource")
    assert body == {
      "resource": MCP_URL,
      "authorization_servers": ["https://fortknox.eu.auth0.com/"],
      "scopes_supported": ["mcp"],
    }

  def test_path_based_location_serves_the_same_document(self) -> None:
    body = build_protected_resource_metadata("https://api.fortknox.example/.well-known/oauth-protected-resource/mcp")
    assert body["resource"] == MCP_URL
    assert body["scopes_supported"] == ["mcp"]

  def test_advertises_the_exact_accounted_namespace_resource_when_requested(self) -> None:
    body = build_protected_resource_metadata("https://api.fortknox.example/.well-known/oauth-protected-resource?tool_namespace=accounted")
    assert body["resource"] == f"{MCP_URL}?tool_namespace=accounted"
    assert body["authorization_servers"] == ["https://fortknox.eu.auth0.com/"]

  def test_path_based_location_reflects_the_namespace_like_the_root(self) -> None:
    body = build_protected_resource_metadata("https://api.fortknox.example/.well-known/oauth-protected-resource/mcp?tool_namespace=accounted")
    assert body["resource"] == f"{MCP_URL}?tool_namespace=accounted"

  @pytest.mark.parametrize("value", ["evil%22", "Accounted", "accounted%20", "", "gnubok"])
  def test_never_echoes_an_arbitrary_namespace_value(self, value: str) -> None:
    body = build_protected_resource_metadata(f"https://api.fortknox.example/.well-known/oauth-protected-resource?tool_namespace={value}")
    assert body["resource"] == MCP_URL

  def test_the_first_namespace_parameter_decides(self) -> None:
    """searchParams.get returns the first value."""
    reflected = build_protected_resource_metadata("https://x.example/?tool_namespace=accounted&tool_namespace=evil")
    ignored = build_protected_resource_metadata("https://x.example/?tool_namespace=evil&tool_namespace=accounted")
    assert reflected["resource"] == f"{MCP_URL}?tool_namespace=accounted"
    assert ignored["resource"] == MCP_URL

  def test_the_resource_path_is_the_mcp_endpoint(self) -> None:
    assert mcp_resource_path() == "/mcp"
