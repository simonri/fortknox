"""Accounted's src/lib/auth/__tests__/narrow-scopes.test.ts (new at f55bc8614): the narrow scopes of crm#1548,
invoices:draft, suppliers:register and dimensions:read. Each is included in its broader grant (SCOPE_INCLUDED_IN), so
no existing key loses a door; a key holding only the narrow scope opens exactly the doors pinned here.

The inclusion cases run against api.api_keys.service.has_scope and scope_catalog.scope_satisfied, the door cases'
MCP halves against the catalogue's TOOL_SCOPE_MAP (at f55bc8614 since auth.delta.03). Their v1 halves read the v1
endpoint registry (listEndpoints, public_api.api.12): those are skipped until their owner lands; each split case keeps its
scenario name. The invoicer case runs against api.auth.invoicer_role.
"""

import pytest
from api.api_keys.scope_catalog import ALL_SCOPES, SCOPE_INCLUDED_IN, TOOL_SCOPE_MAP, find_stage_approve_conflict, scope_satisfied
from api.api_keys.service import has_scope
from api.auth.invoicer_role import INVOICER_API_SCOPES, role_allows_scope

AWAITS_V1_REGISTRY = pytest.mark.skip(reason="listEndpoints (src/lib/api/v1/registry.ts, public_api.api.12) is not ported yet (RULINGS 14)")


class TestScopeInclusion:
  def test_a_broader_grant_satisfies_the_narrow_scope_it_includes(self) -> None:
    assert has_scope(["invoices:write"], "invoices:draft") is True
    assert has_scope(["suppliers:write"], "suppliers:register") is True
    assert has_scope(["reports:read"], "dimensions:read") is True
    assert has_scope(["invoices:read"], "dimensions:read") is True

  def test_a_narrow_scope_never_satisfies_the_broader_door(self) -> None:
    assert has_scope(["invoices:draft"], "invoices:write") is False
    assert has_scope(["invoices:draft", "invoices:read"], "invoices:write") is False
    assert has_scope(["suppliers:register"], "suppliers:write") is False
    assert has_scope(["dimensions:read"], "reports:read") is False
    assert has_scope(["dimensions:read"], "invoices:read") is False

  def test_inclusion_is_not_transitive_across_unrelated_grants(self) -> None:
    assert has_scope(["invoices:read"], "invoices:draft") is False
    assert has_scope(["reports:read"], "invoices:draft") is False
    assert has_scope(["bookkeeping:write"], "suppliers:register") is False
    assert has_scope([], "dimensions:read") is False

  def test_only_the_three_narrow_scopes_are_included_anywhere_each_in_grants_of_its_own_area(self) -> None:
    assert SCOPE_INCLUDED_IN == {
      "invoices:draft": ("invoices:write",),
      "suppliers:register": ("suppliers:write",),
      "dimensions:read": ("reports:read", "invoices:read"),
    }
    for scope in ALL_SCOPES:
      if scope in SCOPE_INCLUDED_IN:
        continue
      # Every other scope is satisfied by itself alone.
      for other in ALL_SCOPES:
        if other != scope:
          assert scope_satisfied([other], scope) is False, (other, scope)


def tools_on(scope: str) -> list[str]:
  return sorted(tool for tool, s in TOOL_SCOPE_MAP.items() if s == scope)


class TestInvoicesDraftOpensOnlyTheDraftDoors:
  @AWAITS_V1_REGISTRY
  def test_v1_create_bulk_create_and_the_draft_patch(self) -> None: ...

  def test_mcp_the_staged_create_and_draft_update(self) -> None:
    assert tools_on("invoices:draft") == ["gnubok_create_invoice", "gnubok_update_invoice"]

  def test_every_door_out_of_draft_stays_on_invoices_write_which_a_draft_only_key_never_satisfies(self) -> None:
    """The MCP half; the v1 half (send, send-peppol, credit, mark-paid, mark-sent, book, cancel, quote-status, DELETE,
    bulk-book) reads the v1 registry and is skipped with it."""
    assert has_scope(["invoices:read", "invoices:draft"], "invoices:write") is False
    for tool in [
      "gnubok_send_invoice",
      "gnubok_send_invoice_peppol",
      "gnubok_credit_invoice",
      "gnubok_mark_invoice_as_paid",
      "gnubok_mark_invoice_as_sent",
      "gnubok_book_invoice",
      "gnubok_bulk_book_invoices",
      "gnubok_delete_draft_invoice",
      "gnubok_convert_invoice",
      "gnubok_set_quote_status",
    ]:
      assert TOOL_SCOPE_MAP[tool] == "invoices:write", tool

  @AWAITS_V1_REGISTRY
  def test_every_v1_door_out_of_draft_stays_on_invoices_write(self) -> None: ...

  def test_an_invoicer_membership_keeps_the_draft_doors_it_reached_through_invoices_write(self) -> None:
    assert "invoices:draft" in INVOICER_API_SCOPES
    assert role_allows_scope("invoicer", "invoices:draft") is True
    assert role_allows_scope("invoicer", "suppliers:register") is False
    assert role_allows_scope("invoicer", "dimensions:read") is False

  def test_stages_so_a_key_holding_it_and_pending_operations_approve_is_a_sod_conflict(self) -> None:
    assert find_stage_approve_conflict(["invoices:draft", "pending_operations:approve"]) == "invoices:draft"
    assert find_stage_approve_conflict(["suppliers:register", "pending_operations:approve"]) == "suppliers:register"


class TestSuppliersRegisterOpensOnlyRegistrationAndItsEdit:
  def test_no_mcp_tool(self) -> None:
    """The MCP half of 'v1: register and the registered-only PATCH; no MCP tool'."""
    assert tools_on("suppliers:register") == []

  @AWAITS_V1_REGISTRY
  def test_v1_register_and_the_registered_only_patch(self) -> None: ...

  @AWAITS_V1_REGISTRY
  def test_approve_book_credit_pay_and_delete_stay_on_suppliers_write(self) -> None: ...


class TestDimensionsRead:
  def test_opens_the_dimension_list_over_mcp_and_nothing_else(self) -> None:
    """The MCP half; the v1 half (GET /companies/:companyId/dimensions only) reads the v1 registry."""
    assert tools_on("dimensions:read") == ["gnubok_list_dimension_values", "gnubok_list_dimensions"]

  @AWAITS_V1_REGISTRY
  def test_opens_the_dimension_list_over_v1_and_nothing_else(self) -> None: ...
