"""api.api_keys.scope_catalog against a dump of Accounted's src/lib/auth/scope-catalog.ts at f55bc8614
(tests/parity/auth/scope_catalog.expected.json, recorded by docs/port/tools/parity/record_auth_scope_catalog.mjs).

Every exported value is compared, so a re-pin that changes the catalogue fails here until the module is regenerated.
The TS module's one unexported table, RECORD_KIND_SCOPES, is pinned through argument_scope_for.
"""

import json
from pathlib import Path
from typing import Any, get_args

import pytest
from api.api_keys import scope_catalog
from api.api_keys.scope_catalog import argument_scope_for

EXPECTED: dict[str, Any] = json.loads((Path(__file__).resolve().parents[1] / "parity" / "auth" / "scope_catalog.expected.json").read_text())


class TestScopeCatalogParity:
  def test_the_scope_ids_labels_and_descriptions(self) -> None:
    assert scope_catalog.API_KEY_SCOPES == EXPECTED["API_KEY_SCOPES"]
    assert list(scope_catalog.API_KEY_SCOPES) == list(EXPECTED["API_KEY_SCOPES"])
    assert list(get_args(scope_catalog.ApiKeyScope.__value__)) == EXPECTED["ALL_SCOPES"]
    assert scope_catalog.ALL_SCOPES == EXPECTED["ALL_SCOPES"]

  def test_the_scope_lists(self) -> None:
    assert scope_catalog.DEFAULT_SCOPES == EXPECTED["DEFAULT_SCOPES"]
    assert scope_catalog.DEFAULT_OAUTH_SCOPES == EXPECTED["DEFAULT_OAUTH_SCOPES"]
    assert scope_catalog.STAGING_SCOPES == EXPECTED["STAGING_SCOPES"]
    assert list(scope_catalog.DIRECT_WRITE_SCOPES) == EXPECTED["DIRECT_WRITE_SCOPES"]
    assert {k: list(v) for k, v in scope_catalog.SCOPE_INCLUDED_IN.items()} == EXPECTED["SCOPE_INCLUDED_IN"]
    assert scope_catalog.SCOPE_GROUPS == EXPECTED["SCOPE_GROUPS"]

  def test_the_tool_maps(self) -> None:
    assert scope_catalog.TOOL_SCOPE_MAP == EXPECTED["TOOL_SCOPE_MAP"]
    assert list(scope_catalog.TOOL_SCOPE_MAP) == list(EXPECTED["TOOL_SCOPE_MAP"])
    assert sorted(scope_catalog.UNSCOPED_TOOLS) == sorted(EXPECTED["UNSCOPED_TOOLS"]["__set"])
    assert scope_catalog.RECORD_KIND_DETAIL_SCOPES == EXPECTED["RECORD_KIND_DETAIL_SCOPES"]
    assert scope_catalog.TOOL_COUNT_BY_SCOPE == EXPECTED["TOOL_COUNT_BY_SCOPE"]

  def test_no_tool_is_both_scoped_and_unscoped(self) -> None:
    assert set(scope_catalog.TOOL_SCOPE_MAP).isdisjoint(scope_catalog.UNSCOPED_TOOLS)


class TestArgumentScopeFor:
  @pytest.mark.parametrize(
    "args,expected",
    [
      ({"customer_id": "c1"}, None),
      ({"supplier_id": "s1"}, "suppliers:read"),
      ({"party_id": "p1"}, "suppliers:read"),
      ({"party_id": "   ", "customer_id": "c1"}, None),
      ({"supplier_id": 7}, None),
    ],
  )
  def test_get_party_through_a_supplier_or_a_bare_party_needs_suppliers_read(self, args: dict[str, object], expected: str | None) -> None:
    assert argument_scope_for("gnubok_get_party", args) == expected

  @pytest.mark.parametrize(
    "record_ref,expected",
    [
      ("transaction:abc", "transactions:read"),
      (" invoice:abc", "invoices:read"),
      ("supplier_invoice:abc", "suppliers:read"),
      ("skattekonto_transaction:abc", "reconciliation:read"),
      ("journal_entry:abc", None),
      ("document:abc", None),
      ("0b7c6f6e-2f4a-4c1e-9d55-3a1f0c2b9e10", None),
      (None, None),
    ],
  )
  def test_get_record_opens_a_ledger_kind_only_under_its_own_read_scope(self, record_ref: object, expected: str | None) -> None:
    assert argument_scope_for("gnubok_get_record", {"record_ref": record_ref}) == expected

  def test_other_tools_need_nothing_more(self) -> None:
    assert argument_scope_for("gnubok_list_invoices", {"supplier_id": "s1", "record_ref": "invoice:x"}) is None
