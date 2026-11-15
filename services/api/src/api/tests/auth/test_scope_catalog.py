"""Accounted's src/lib/auth/__tests__/scope-catalog.test.ts and scopes.test.ts against api.api_keys.scope_catalog and
api.api_keys.scopes.

The two cases that read the next-intl catalogues (src/messages/{sv,en}.json) read Fortknox's copies at
apps/web/src/messages (PLAN 4.7: copied verbatim) and are skipped until a web chunk adds them.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
from api.api_keys import scope_catalog
from api.api_keys import service as api_keys
from api.api_keys.scope_catalog import ALL_SCOPES, API_KEY_SCOPES, SCOPE_GROUPS, TOOL_COUNT_BY_SCOPE, TOOL_SCOPE_MAP, scope_kind
from api.api_keys.scopes import resolve_required_scope

MESSAGES = Path(__file__).resolve().parents[6] / "apps" / "web" / "src" / "messages"
needs_messages = pytest.mark.skipif(not (MESSAGES / "sv.json").exists(), reason="apps/web/src/messages lands with the web chunks (PLAN 4.7)")


def messages(locale: str) -> dict[str, Any]:
  return json.loads((MESSAGES / f"{locale}.json").read_text())


class TestScopeGroups:
  def test_covers_every_scope_exactly_once(self) -> None:
    occurrences: dict[str, int] = {}
    for group in SCOPE_GROUPS:
      for scope in group["scopes"]:
        occurrences[scope] = occurrences.get(scope, 0) + 1
    assert [s for s in ALL_SCOPES if s not in occurrences] == []
    assert [s for s, n in occurrences.items() if n > 1] == []

  def test_only_references_scopes_that_exist_in_the_catalogue(self) -> None:
    for group in SCOPE_GROUPS:
      for scope in group["scopes"]:
        assert scope in API_KEY_SCOPES

  def test_has_unique_domains_and_lists_the_read_scope_first(self) -> None:
    domains = [g["domain"] for g in SCOPE_GROUPS]
    assert len(set(domains)) == len(domains)
    for group in SCOPE_GROUPS:
      kinds = [scope_kind(s) for s in group["scopes"]]
      if "read" in kinds:
        assert kinds.index("read") == 0


class TestSieIntakeScopes:
  def test_lets_a_read_key_stage_and_preflight_and_keeps_the_ledger_write_behind_bookkeeping_write(self) -> None:
    assert TOOL_SCOPE_MAP["gnubok_sie_preflight"] == "reports:read"
    assert TOOL_SCOPE_MAP["gnubok_create_sie_upload"] == "reports:read"
    assert TOOL_SCOPE_MAP["gnubok_sie_import_status"] == "reports:read"
    assert TOOL_SCOPE_MAP["gnubok_import_sie"] == "bookkeeping:write"
    assert TOOL_SCOPE_MAP["gnubok_undo_sie_import"] == "bookkeeping:write"


class TestToolCountByScope:
  def test_has_an_entry_for_every_scope_and_none_for_anything_else(self) -> None:
    assert sorted(TOOL_COUNT_BY_SCOPE) == sorted(ALL_SCOPES)

  def test_equals_the_number_of_tool_scope_map_entries_per_scope(self) -> None:
    for scope in ALL_SCOPES:
      assert TOOL_COUNT_BY_SCOPE[scope] == sum(1 for s in TOOL_SCOPE_MAP.values() if s == scope), scope
    assert sum(TOOL_COUNT_BY_SCOPE.values()) == len(TOOL_SCOPE_MAP)

  def test_only_maps_tools_to_scopes_that_exist(self) -> None:
    for tool, scope in TOOL_SCOPE_MAP.items():
      assert scope in API_KEY_SCOPES, tool


class TestLabels:
  def test_carries_no_hand_written_tool_counts(self) -> None:
    for scope, meta in API_KEY_SCOPES.items():
      assert not re.search(r"\(\d+ verktyg\)", meta["description"]), scope
      assert not re.search(r"\(\d+ verktyg\)", meta["label"]), scope

  def test_formats_every_label_as_omrade_verb(self) -> None:
    for meta in API_KEY_SCOPES.values():
      assert re.match(r"^[^:]+: .+$", meta["label"])


class TestPendingOperationsLabels:
  def test_names_the_scopes_and_their_group_agentforslag_in_the_catalogue(self) -> None:
    assert API_KEY_SCOPES["pending_operations:read"]["label"] == "Agentförslag: läs"
    assert API_KEY_SCOPES["pending_operations:approve"]["label"] == "Agentförslag: godkänn"
    assert next(g for g in SCOPE_GROUPS if g["domain"] == "pending_operations")["label"] == "Agentförslag"

  @needs_messages
  def test_names_the_group_in_the_api_key_dialog(self) -> None:
    assert messages("sv")["settings_api_keys"]["group_pending_operations"] == "Agentförslag"
    assert messages("en")["settings_api_keys"]["group_pending_operations"] == "Agent proposals"

  @needs_messages
  def test_leaves_no_staging_jargon_in_labels_agentforslag_copy_or_sod_dialog(self) -> None:
    for scope, meta in API_KEY_SCOPES.items():
      assert not re.search(r"stagade operationer", meta["label"], re.I), scope
    for scope in ("pending_operations:read", "pending_operations:approve"):
      assert not re.search(r"stag|pending_operations|committa", API_KEY_SCOPES[scope]["description"], re.I), scope
    assert "Stagade operationer" not in [g["label"] for g in SCOPE_GROUPS]
    sv, en = messages("sv")["settings_api_keys"], messages("en")["settings_api_keys"]
    for key in ("scope_pending_operations_read", "scope_pending_operations_approve", "sod_warning", "sod_dialog_description"):
      assert not re.search(r"stag|pending_operations|committa", sv[key], re.I)
      assert not re.search(r"stag|pending_operations", en[key], re.I)


class TestScopeKind:
  def test_treats_read_as_read_and_everything_else_as_an_elevated_grant(self) -> None:
    assert scope_kind("transactions:read") == "read"
    assert scope_kind("transactions:write") == "write"
    assert scope_kind("webhooks:manage") == "write"
    assert scope_kind("pending_operations:approve") == "write"
    assert scope_kind("reconciliation:signoff") == "write"


class TestApiKeysReExports:
  def test_exposes_the_same_catalogue_objects(self) -> None:
    assert api_keys.API_KEY_SCOPES is scope_catalog.API_KEY_SCOPES
    assert api_keys.SCOPE_GROUPS is scope_catalog.SCOPE_GROUPS
    assert api_keys.TOOL_SCOPE_MAP is scope_catalog.TOOL_SCOPE_MAP
    assert api_keys.TOOL_COUNT_BY_SCOPE is scope_catalog.TOOL_COUNT_BY_SCOPE
    assert api_keys.ALL_SCOPES is scope_catalog.ALL_SCOPES


# ── scopes.test.ts ───────────────────────────────────────────────────────────────────────────────────────────

C = "8fd5b1f4-1111-2222-3333-444455556666"
R = "0b6c7d8e-1111-2222-3333-444455556666"


class TestResolveRequiredScope:
  def test_returns_public_for_the_health_endpoint(self) -> None:
    assert resolve_required_scope("GET", "/api/v1/health") == "public"

  def test_returns_public_for_openapi_json(self) -> None:
    assert resolve_required_scope("GET", "/api/v1/openapi.json") == "public"

  def test_resolves_companies_read_for_get_companies(self) -> None:
    assert resolve_required_scope("GET", "/api/v1/companies") == "companies:read"

  def test_resolves_param_patterns_to_a_single_scope(self) -> None:
    assert resolve_required_scope("GET", f"/api/v1/companies/{C}/customers/{R}") == "customers:read"

  def test_resolves_the_inbox_items_stamp_verb(self) -> None:
    assert resolve_required_scope("POST", f"/api/v1/companies/{C}/inbox-items/{R}/stamp") == "documents:write"

  def test_returns_none_for_unknown_paths(self) -> None:
    assert resolve_required_scope("GET", "/api/v1/non-existent") is None

  def test_does_not_match_the_wrong_http_method(self) -> None:
    assert resolve_required_scope("DELETE", "/api/v1/companies") is None

  def test_does_not_let_param_greedily_consume_slashes(self) -> None:
    assert resolve_required_scope("GET", "/api/v1/companies/abc/extra") is None
