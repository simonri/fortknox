"""Ports of src/lib/entitlements/__tests__/capability-maps.test.ts (6 cases) and extension-gating.test.ts (3 cases), all
ported over api.companies.entitlement_keys. requiredCapabilityForExtension's `undefined` is None."""

from api.companies.entitlement_keys import (
  CAPABILITY,
  CONNECTOR_CAPABILITIES,
  EXTENSION_REQUIRED_CAPABILITY,
  MCP_TOOL_CAPABILITY_MAP,
  PAID_CAPABILITIES,
  PAID_OPERATION_CAPABILITY_MAP,
  is_connector_capability,
  required_capability_for_extension,
)

# MCP tools that invoke a paid capability directly (no stage-commit round trip), so they are gated at DISPATCH only
# and have no commit-time (operation-map) counterpart.
DISPATCH_ONLY_MCP_TOOLS = {
  "gnubok_upload_document",
  "gnubok_create_document_upload",
  "gnubok_complete_document_upload",
  # Onboarding connect-link tools: read status + hand out a browser link; no commit counterpart.
  "gnubok_connect_bank",
  "gnubok_connect_skatteverket",
  # Agent-triggered PSD2 sync: inline Enable Banking call, no staged operation.
  "gnubok_sync_bank",
}


class TestMcpToolCapabilityMap:
  def test_gates_exactly_the_paid_mcp_tools(self) -> None:
    assert MCP_TOOL_CAPABILITY_MAP == {
      "gnubok_send_invoice": CAPABILITY.email_send,
      "gnubok_send_payslips": CAPABILITY.email_send,
      "gnubok_vat_declaration_submit": CAPABILITY.skatteverket,
      "gnubok_agi_submit": CAPABILITY.skatteverket,
      "gnubok_connect_bank": CAPABILITY.bank_sync,
      "gnubok_sync_bank": CAPABILITY.bank_sync,
      "gnubok_connect_skatteverket": CAPABILITY.skatteverket,
      "gnubok_upload_document": CAPABILITY.ai,
      "gnubok_create_document_upload": CAPABILITY.ai,
      "gnubok_complete_document_upload": CAPABILITY.ai,
    }

  def test_only_maps_tools_to_paid_capabilities(self) -> None:
    for key in MCP_TOOL_CAPABILITY_MAP.values():
      assert key in PAID_CAPABILITIES


class TestPaidOperationCapabilityMap:
  def test_gates_exactly_the_paid_pending_operation_types(self) -> None:
    assert PAID_OPERATION_CAPABILITY_MAP == {
      "send_invoice": CAPABILITY.email_send,
      "send_payslips": CAPABILITY.email_send,
      "submit_vat_declaration": CAPABILITY.skatteverket,
      "submit_agi": CAPABILITY.skatteverket,
    }

  def test_only_maps_operations_to_paid_capabilities(self) -> None:
    for key in PAID_OPERATION_CAPABILITY_MAP.values():
      assert key in PAID_CAPABILITIES

  def test_covers_the_same_capabilities_as_the_staging_mcp_tools(self) -> None:
    staging_mcp_caps = {cap for tool, cap in MCP_TOOL_CAPABILITY_MAP.items() if tool not in DISPATCH_ONLY_MCP_TOOLS}
    assert set(PAID_OPERATION_CAPABILITY_MAP.values()) == staging_mcp_caps


class TestConnectorCapabilities:
  def test_names_only_real_capability_keys_with_the_two_connector_only_keys_outside_the_paid_set(self) -> None:
    every = {v for k, v in vars(type(CAPABILITY)).items() if not k.startswith("_")}
    for key in CONNECTOR_CAPABILITIES:
      assert key in every, key
    assert list(CONNECTOR_CAPABILITIES) == ["bank_sync", "skatteverket", "org_lookup", "migration", "peppol"]
    # org_lookup and migration stay free on hosted (not PAID) but still need the hosted services.
    assert "org_lookup" not in PAID_CAPABILITIES
    assert "migration" not in PAID_CAPABILITIES
    assert is_connector_capability("ai") is False
    assert is_connector_capability("bank_sync") is True


class TestRequiredCapabilityForExtension:
  def test_gates_the_invoice_inbox_workspace_on_the_ai_capability(self) -> None:
    assert required_capability_for_extension("general", "invoice-inbox") == CAPABILITY.ai

  def test_returns_none_for_extensions_that_stay_open(self) -> None:
    assert required_capability_for_extension("general", "enable-banking") is None
    assert required_capability_for_extension("general", "tic") is None
    assert required_capability_for_extension("general", "does-not-exist") is None

  def test_keys_the_map_by_sector_slash_slug(self) -> None:
    assert EXTENSION_REQUIRED_CAPABILITY["general/invoice-inbox"] == CAPABILITY.ai
