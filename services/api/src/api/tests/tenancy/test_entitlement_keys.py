"""Ports of src/lib/entitlements/__tests__/capability-maps.test.ts (8 cases) and extension-gating.test.ts (4 cases)
over api.companies.entitlement_keys. requiredCapabilityForExtension's `undefined` is None.

The cases are at the f55bc8614 pin; the ones keys.ts changed hold behind_pin on src/lib/entitlements/keys.ts until
tenancy.delta.08 brings entitlement_keys.py to the pin."""

from api.companies import entitlement_keys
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
from api.tests.port_manifest import behind_pin

KEYS_AT_PIN = behind_pin("files", "src/lib/entitlements/keys.ts", "the capability maps at the pin (tenancy.delta.08)")

# MCP tools that invoke a paid capability directly (no stage-commit round trip), so they are gated at DISPATCH only
# and have no commit-time (operation-map) counterpart.
DISPATCH_ONLY_MCP_TOOLS = {
  # Onboarding connect-link tools: read status + hand out a browser link; no commit counterpart.
  "gnubok_connect_bank",
  "gnubok_connect_skatteverket",
  # Agent-triggered PSD2 sync: inline Enable Banking call, no staged operation.
  "gnubok_sync_bank",
}


class TestMcpToolCapabilityMap:
  @KEYS_AT_PIN
  def test_gates_exactly_the_paid_mcp_tools_the_document_uploads_gate_only_their_ocr_call(self) -> None:
    assert MCP_TOOL_CAPABILITY_MAP == {
      "gnubok_send_invoice": CAPABILITY.email_send,
      # salary-runs.send-payslips emails employees: the same paid chokepoint.
      "gnubok_send_payslips": CAPABILITY.email_send,
      "gnubok_vat_declaration_submit": CAPABILITY.skatteverket,
      "gnubok_agi_submit": CAPABILITY.skatteverket,
      "gnubok_connect_bank": CAPABILITY.bank_sync,
      "gnubok_sync_bank": CAPABILITY.bank_sync,
      "gnubok_connect_skatteverket": CAPABILITY.skatteverket,
      # Sending a document (or a locked årsredovisning) for BankID signing.
      "gnubok_request_signature": CAPABILITY.signing,
      "gnubok_request_arsredovisning_signatures": CAPABILITY.signing,
    }

  def test_only_maps_tools_to_paid_capabilities(self) -> None:
    for key in MCP_TOOL_CAPABILITY_MAP.values():
      assert key in PAID_CAPABILITIES


class TestPaidOperationCapabilityMap:
  @KEYS_AT_PIN
  def test_gates_exactly_the_paid_pending_operation_types(self) -> None:
    assert PAID_OPERATION_CAPABILITY_MAP == {
      "send_invoice": CAPABILITY.email_send,
      "send_payslips": CAPABILITY.email_send,
      "reminder_daily_batch": CAPABILITY.email_send,
      "submit_vat_declaration": CAPABILITY.skatteverket,
      "submit_agi": CAPABILITY.skatteverket,
      "request_signature": CAPABILITY.signing,
      "request_arsredovisning_signatures": CAPABILITY.signing,
    }

  def test_only_maps_operations_to_paid_capabilities(self) -> None:
    for key in PAID_OPERATION_CAPABILITY_MAP.values():
      assert key in PAID_CAPABILITIES

  @KEYS_AT_PIN
  def test_covers_the_same_capabilities_as_the_staging_mcp_tools(self) -> None:
    # Parity applies to staging tools only: an op that can be staged via MCP or approved in the UI must be gated on
    # both transports.
    staging_mcp_caps = {cap for tool, cap in MCP_TOOL_CAPABILITY_MAP.items() if tool not in DISPATCH_ONLY_MCP_TOOLS}
    assert set(PAID_OPERATION_CAPABILITY_MAP.values()) == staging_mcp_caps


class TestConnectorCapabilities:
  @KEYS_AT_PIN
  def test_names_only_real_capability_keys_with_the_two_connector_only_keys_outside_the_paid_set(self) -> None:
    every = {v for k, v in vars(type(CAPABILITY)).items() if not k.startswith("_")}
    for key in CONNECTOR_CAPABILITIES:
      assert key in every, key
    assert list(CONNECTOR_CAPABILITIES) == ["bank_sync", "skatteverket", "org_lookup", "migration", "peppol", "collections"]
    # org_lookup and migration stay free on hosted (not PAID) but still need the hosted services.
    assert "org_lookup" not in PAID_CAPABILITIES
    assert "migration" not in PAID_CAPABILITIES
    assert is_connector_capability("ai") is False
    assert is_connector_capability("bank_sync") is True


class TestPaidPlanOnlyAndTrialCapabilities:
  @KEYS_AT_PIN
  def test_puts_collections_in_the_trial_like_every_other_paid_key(self) -> None:
    paid_plan_only = entitlement_keys.PAID_PLAN_ONLY_CAPABILITIES  # type: ignore[attr-defined]
    trial = entitlement_keys.TRIAL_CAPABILITIES  # type: ignore[attr-defined]
    assert list(paid_plan_only) == []
    assert "collections" in PAID_CAPABILITIES
    assert "collections" in trial

  @KEYS_AT_PIN
  def test_makes_the_trial_set_exactly_the_paid_set_minus_the_paid_plan_only_keys_in_order(self) -> None:
    paid_plan_only = entitlement_keys.PAID_PLAN_ONLY_CAPABILITIES  # type: ignore[attr-defined]
    trial = entitlement_keys.TRIAL_CAPABILITIES  # type: ignore[attr-defined]
    assert list(trial) == [k for k in PAID_CAPABILITIES if k not in paid_plan_only]
    assert len(trial) + len(paid_plan_only) == len(PAID_CAPABILITIES)


class TestRequiredCapabilityForExtension:
  @KEYS_AT_PIN
  def test_leaves_the_invoice_inbox_workspace_open_on_every_plan(self) -> None:
    # The inbox and the Kivra and Billo mailboxes that deliver into it are open on every plan; only the AI reading is
    # gated, where it runs.
    assert required_capability_for_extension("general", "invoice-inbox") is None
    assert EXTENSION_REQUIRED_CAPABILITY.get("general/invoice-inbox") is None

  def test_returns_none_for_extensions_that_stay_open(self) -> None:
    assert required_capability_for_extension("general", "enable-banking") is None
    assert required_capability_for_extension("general", "tic") is None
    assert required_capability_for_extension("general", "does-not-exist") is None


class TestExtensionLockedInSandbox:
  @KEYS_AT_PIN
  def test_keeps_the_inbox_locked_for_the_sandbox_company_although_it_needs_no_capability(self) -> None:
    assert entitlement_keys.extension_locked_in_sandbox("general", "invoice-inbox") is True  # type: ignore[attr-defined]

  @KEYS_AT_PIN
  def test_leaves_every_other_open_extension_unlocked(self) -> None:
    locked = entitlement_keys.extension_locked_in_sandbox  # type: ignore[attr-defined]
    assert locked("general", "enable-banking") is False
    assert locked("other", "invoice-inbox") is False
    assert locked("general", "does-not-exist") is False
