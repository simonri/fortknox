"""Port of src/lib/permissions/__tests__/presets.test.ts at the f55bc8614 pin (14 cases, 14 ported; 1 needs_stub).

The catalog and the role presets: twelve permissions with copy in both languages, presets that reproduce today's roles,
overrides that only narrow, and the API role ceiling (capScopesForRole) expressed by the scope doors.

capScopesForRole lived in lib/auth/oauth-allowlist.ts, Accounted's own MCP OAuth server, which Fortknox replaces with
Auth0 DCR (PLAN 4.4; the row is closed as replaced), so no Fortknox code caps a key's scopes by role. The rule the TS
compared the scope doors with is spelled here as `cap_scopes_for_role`, as oauth-allowlist.ts wrote it. The copy is
read from the web app's message catalogs, which the TS imported as @/messages.

One ceiling case waits for the pinned scope catalogue (auth.delta.03): api.api_keys.scope_catalog does not yet know
invoices:draft, which INVOICER_API_SCOPES holds, so the invoicer's covered scopes cannot equal its scope list until it
does. The other ceiling cases run over the scopes the catalogue knows today.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from api.api_keys.scope_catalog import ALL_SCOPES, scope_kind
from api.auth.invoicer_role import INVOICER_API_SCOPES, is_invoicer_role
from api.common.shared_types import CompanyRole
from api.companies.member_permissions.catalog import PERMISSION_CATALOG, PERMISSIONS, is_permission, permission_message_key
from api.companies.member_permissions.doors import SCOPE_DOORS
from api.companies.member_permissions.presets import ROLE_PRESETS, effective_person_permissions, preset_has

ROLES: list[CompanyRole] = ["owner", "admin", "member", "viewer", "invoicer"]
MESSAGES = Path(__file__).resolve().parents[6] / "apps/web/src/messages"
PINNED_SCOPE_CATALOG = "src/lib/auth/scope-catalog.ts:API_KEY_SCOPES at the f55bc8614 pin (auth.delta.03)"

_WRITER_ROLES = frozenset({"owner", "admin", "member"})


def cap_scopes_for_role(scopes: list[str], role: str | None) -> list[str]:
  """lib/auth/oauth-allowlist.ts capScopesForRole: writers keep every scope, the invoicer its own, anyone else reads."""
  if role is not None and role in _WRITER_ROLES:
    return list(scopes)
  if is_invoicer_role(role):
    return [s for s in scopes if s in INVOICER_API_SCOPES]
  return [s for s in scopes if scope_kind(s) == "read"]


def catalog(lang: str) -> dict[str, Any]:
  return json.loads((MESSAGES / f"{lang}.json").read_text(encoding="utf-8"))


def message(messages: Any, key: str) -> Any:
  node = messages
  for part in key.split("."):
    node = node.get(part) if isinstance(node, dict) else None
  return node


class TestPermissionCatalog:
  def test_has_the_twelve_permissions_each_defined_once_under_its_own_id(self) -> None:
    assert len(PERMISSIONS) == 12
    assert len(set(PERMISSIONS)) == 12
    assert sorted(PERMISSION_CATALOG) == sorted(PERMISSIONS)
    for p in PERMISSIONS:
      assert PERMISSION_CATALOG[p].id == p
    assert is_permission("bookkeeping.write") is True
    assert is_permission("bookkeeping:write") is False

  def test_keeps_members_settings_and_agents_autonomy_from_every_agent_and_nothing_else(self) -> None:
    assert sorted(p for p in PERMISSIONS if not PERMISSION_CATALOG[p].agent_may_hold) == ["agents.autonomy", "members", "settings"]

  def test_has_a_label_and_a_description_in_swedish_and_english(self) -> None:
    sv, en = catalog("sv"), catalog("en")
    for p in PERMISSIONS:
      definition = PERMISSION_CATALOG[p]
      assert definition.label_key == f"permissions.{permission_message_key(p)}.label"
      for messages in (sv, en):
        assert isinstance(message(messages, definition.label_key), str), definition.label_key
        assert isinstance(message(messages, definition.description_key), str), definition.description_key
    assert message(sv, "permissions.bookkeeping_read.label") == "Läsa bokföring och rapporter"
    assert message(sv, "permissions.agents_autonomy.label") == "Ge agenter Gör själv"
    assert sorted(message(sv, "permissions")) == sorted(message(en, "permissions"))

  def test_says_plainly_that_ledger_totals_stay_visible_without_payroll_read(self) -> None:
    assert "bokföringen syns ändå" in message(catalog("sv"), PERMISSION_CATALOG["payroll.read"].description_key)


class TestRolePresets:
  def test_gives_owner_and_admin_everything(self) -> None:
    for role in ("owner", "admin"):
      assert sorted(ROLE_PRESETS[role]) == sorted(PERMISSIONS)

  def test_gives_a_member_everything_but_who_may_do_what_and_the_company_settings(self) -> None:
    assert sorted(p for p in PERMISSIONS if not preset_has("member", p)) == ["agents.autonomy", "members", "settings"]

  def test_gives_a_viewer_reading_and_connecting_an_invoicer_invoicing_and_connecting(self) -> None:
    assert sorted(ROLE_PRESETS["viewer"]) == ["agents.connect", "bookkeeping.read", "payroll.read"]
    assert sorted(ROLE_PRESETS["invoicer"]) == ["agents.connect", "invoicing"]

  def test_lets_overrides_narrow_never_widen_with_agents_autonomy_for_a_member_as_the_one_extra(self) -> None:
    assert "invoicing" not in effective_person_permissions("member", {"invoicing": False})
    assert "members" not in effective_person_permissions("admin", {"members": False})
    assert "bookkeeping.write" not in effective_person_permissions("viewer", {"bookkeeping.write": True})
    assert "settings" not in effective_person_permissions("member", {"settings": True})
    assert "agents.autonomy" in effective_person_permissions("member", {"agents.autonomy": True})
    assert "agents.autonomy" not in effective_person_permissions("viewer", {"agents.autonomy": True})
    assert "agents.autonomy" not in effective_person_permissions("invoicer", {"agents.autonomy": True})

  def test_keeps_everything_for_the_owner_whatever_the_overrides_say(self) -> None:
    assert len(effective_person_permissions("owner", {"members": False, "settings": False})) == len(PERMISSIONS)

  def test_gives_an_unknown_or_missing_role_nothing(self) -> None:
    assert len(effective_person_permissions(None)) == 0
    assert len(effective_person_permissions("superuser")) == 0
    assert len(effective_person_permissions("constructor")) == 0

  def test_without_overrides_is_exactly_the_preset(self) -> None:
    for role in ROLES:
      assert sorted(effective_person_permissions(role)) == sorted(ROLE_PRESETS[role])


def covered_by(role: CompanyRole, scope: str) -> bool:
  """A scope's door is covered by the role's preset exactly when the role may hold the scope today. Owner, admin and
  member hold every scope today; where a member's key holds one whose door needs settings or members (companies:write,
  service_accounts:manage), the door itself checks for an owner or admin, as it does today."""
  door = SCOPE_DOORS.get(scope)
  if not door:
    return False
  return preset_has(role, door.permission) or (door.or_permission is not None and preset_has(role, door.or_permission))


class TestTheApiRoleCeilingThroughTheScopeDoors:
  @pytest.mark.parametrize("role", ["viewer", "invoicer"])
  def test_matches_cap_scopes_for_role(self, role: CompanyRole) -> None:
    held = set(cap_scopes_for_role(list(ALL_SCOPES), role))
    for scope in ALL_SCOPES:
      if SCOPE_DOORS[scope] is None:
        continue  # approving: decided per staged operation
      assert covered_by(role, scope) == (scope in held), f"{role} {scope}"

  def test_reads_every_read_scope_so_a_viewer_holds_them_all(self) -> None:
    for scope in ALL_SCOPES:
      if scope_kind(scope) == "read":
        door = SCOPE_DOORS[scope]
        assert door is not None and door.effect == "read", scope

  @pytest.mark.needs_stub(PINNED_SCOPE_CATALOG)
  def test_gives_the_invoicer_exactly_its_scopes(self) -> None:
    covered = sorted(s for s in ALL_SCOPES if covered_by("invoicer", s))
    assert covered == sorted(INVOICER_API_SCOPES)
