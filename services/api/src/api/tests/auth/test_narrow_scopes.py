"""Accounted's src/lib/auth/__tests__/narrow-scopes.test.ts (new at f55bc8614): the narrow scopes of crm#1548,
invoices:draft, suppliers:register and dimensions:read. Each is included in its broader grant (SCOPE_INCLUDED_IN), so
no existing key loses a door; a key holding only the narrow scope opens exactly the doors pinned here.

The inclusion cases run against api.api_keys.service.has_scope and scope_catalog.scope_satisfied. The door cases read
the catalogue's TOOL_SCOPE_MAP and the v1 endpoint registry, and the invoicer case lib/auth/invoicer-role.ts: they wait
for scope-catalog.ts at f55bc8614 (auth.delta.03) and the owners of those registries, and are skipped until then.
"""

import pytest
from api.api_keys.scope_catalog import ALL_SCOPES, SCOPE_INCLUDED_IN, find_stage_approve_conflict, scope_satisfied
from api.api_keys.service import has_scope

AWAITS_CATALOGUE = pytest.mark.skip(reason="the narrow scopes' doors land with scope-catalog.ts at f55bc8614 (auth.delta.03) and the v1 registry")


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


@AWAITS_CATALOGUE
class TestInvoicesDraftOpensOnlyTheDraftDoors:
  def test_v1_create_bulk_create_and_the_draft_patch(self) -> None: ...

  def test_mcp_the_staged_create_and_draft_update(self) -> None: ...

  def test_every_door_out_of_draft_stays_on_invoices_write(self) -> None: ...

  def test_an_invoicer_membership_keeps_the_draft_doors_it_reached_through_invoices_write(self) -> None: ...

  def test_stages_so_a_key_holding_it_and_pending_operations_approve_is_a_sod_conflict(self) -> None:
    assert find_stage_approve_conflict(["invoices:draft", "pending_operations:approve"]) == "invoices:draft"
    assert find_stage_approve_conflict(["suppliers:register", "pending_operations:approve"]) == "suppliers:register"


@AWAITS_CATALOGUE
class TestSuppliersRegisterOpensOnlyRegistrationAndItsEdit:
  def test_v1_register_and_the_registered_only_patch_no_mcp_tool(self) -> None: ...

  def test_approve_book_credit_pay_and_delete_stay_on_suppliers_write(self) -> None: ...


@AWAITS_CATALOGUE
class TestDimensionsRead:
  def test_opens_the_dimension_list_v1_and_mcp_and_nothing_else(self) -> None: ...
