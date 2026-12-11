"""api.companies.member_permissions.catalog (port of src/lib/permissions/catalog.ts, which has no test of its own at the
f55bc8614 pin; decide.test.ts reads it). The values are pinned to the TS by tests/parity/tenancy/test_parity_package_doors.py."""

import dataclasses

import pytest
from api.companies.member_permissions.catalog import PERMISSION_CATALOG, PERMISSIONS, is_permission, permission_message_key


class TestPermissionCatalog:
  def test_defines_every_permission_once_in_permissions_order(self) -> None:
    assert list(PERMISSION_CATALOG) == list(PERMISSIONS)
    for permission, definition in PERMISSION_CATALOG.items():
      assert definition.id == permission

  def test_keys_the_messages_with_the_first_dot_as_an_underscore(self) -> None:
    assert permission_message_key("bookkeeping.read") == "bookkeeping_read"
    assert PERMISSION_CATALOG["payments.prepare"].label_key == "permissions.payments_prepare.label"
    assert PERMISSION_CATALOG["members"].description_key == "permissions.members.description"

  def test_lets_no_agent_hold_what_changes_who_may_do_what_or_the_company_itself(self) -> None:
    assert [p for p, d in PERMISSION_CATALOG.items() if not d.agent_may_hold] == ["agents.autonomy", "members", "settings"]

  def test_knows_its_own_permissions_only(self) -> None:
    assert is_permission("periods")
    assert not is_permission("bookkeeping")
    assert not is_permission("Periods")

  def test_freezes_the_data(self) -> None:
    with pytest.raises(TypeError):
      PERMISSION_CATALOG["periods"] = PERMISSION_CATALOG["members"]  # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
      PERMISSION_CATALOG["periods"].agent_may_hold = False  # type: ignore[misc]
