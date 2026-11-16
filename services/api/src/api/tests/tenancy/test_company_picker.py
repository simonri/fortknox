"""Port of src/lib/company/__tests__/company-picker.test.ts (14 cases).

listUserCompaniesForPicker runs on rows in the test database (the TS mocked getUserCompanies and the company_settings
read); the membership-failure case makes the database refuse."""

import pytest
from api.companies.company_picker import PickerCompany, list_user_companies_for_picker, parse_company_access_choices, resolve_company_selection
from api.models.user import User
from api.tests.fixtures.pg import insert_company, insert_company_member
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
C = "33333333-3333-4333-8333-333333333333"


@pytest.mark.asyncio
class TestListUserCompaniesForPicker:
  async def test_skips_archived_memberships_prefers_company_settings_names_and_puts_the_active_company_first(self, session: AsyncSession, user: User) -> None:
    alpha = await insert_company(session, user.id, name="Alpha AB")
    beta = await insert_company(session, user.id, name="Beta AB")
    gone = await insert_company(session, user.id, name="Gone AB")
    gamma = await insert_company(session, user.id, name="Gamma AB")
    for company_id, role in ((alpha, "owner"), (beta, "member"), (gone, "owner"), (gamma, "viewer")):
      await insert_company_member(session, company_id, user.id, role)
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": gone})
    await session.execute(text("INSERT INTO company_settings (company_id, company_name) VALUES (:c, 'Beta Konsult AB')"), {"c": beta})

    result = await list_user_companies_for_picker(session, user.id, active_company_id=str(beta))

    # Membership order (company_members.id), with the active company moved first.
    membership_order = [
      str(r.company_id)
      for r in await session.execute(text("SELECT company_id FROM company_members WHERE user_id = :u ORDER BY id"), {"u": user.id})
      if r.company_id != gone
    ]
    names = {str(alpha): ("Alpha AB", "owner"), str(beta): ("Beta Konsult AB", "member"), str(gamma): ("Gamma AB", "viewer")}
    expected_order = [str(beta)] + [c for c in membership_order if c != str(beta)]
    assert result == [PickerCompany(company_id=c, name=names[c][0], role=names[c][1]) for c in expected_order]

  async def test_returns_an_empty_list_when_there_are_no_live_memberships(self, session: AsyncSession, user: User) -> None:
    assert await list_user_companies_for_picker(session, user.id) == []

  async def test_propagates_a_membership_lookup_failure_instead_of_returning_an_empty_list(self, session: AsyncSession, user: User) -> None:
    await session.execute(text("ALTER TABLE company_members RENAME TO company_members_unavailable"))
    with pytest.raises(SQLAlchemyError):
      await list_user_companies_for_picker(session, user.id)


MEMBERSHIPS = [PickerCompany(A, "Alpha AB", "owner"), PickerCompany(B, "Beta AB", "owner"), PickerCompany(C, "Gamma AB", "owner")]


class TestResolveCompanySelection:
  def test_keeping_every_company_selected_is_unrestricted_defaulting_to_the_active_company(self) -> None:
    selection = resolve_company_selection([C, A, B], MEMBERSHIPS, B)
    assert selection is not None
    assert (selection.company_ids, selection.read_only_company_ids, selection.default_company_id) == (None, None, B)

  def test_a_strict_subset_is_carried_in_picker_order_and_keeps_the_active_company_as_default_when_ticked(self) -> None:
    selection = resolve_company_selection([C, A], MEMBERSHIPS, A)
    assert selection is not None
    assert (selection.company_ids, selection.read_only_company_ids, selection.default_company_id) == ([A, C], None, A)

  def test_hands_the_default_to_the_first_ticked_company_when_the_active_one_is_unticked(self) -> None:
    selection = resolve_company_selection([C, B], MEMBERSHIPS, A)
    assert selection is not None
    assert (selection.company_ids, selection.read_only_company_ids, selection.default_company_id) == ([B, C], None, B)

  def test_ignores_ids_outside_the_memberships_non_uuid_values_and_duplicates(self) -> None:
    selection = resolve_company_selection(["99999999-9999-4999-8999-999999999999", "not-a-uuid", 42, A, A.upper()], MEMBERSHIPS, A)
    assert selection is not None
    assert (selection.company_ids, selection.read_only_company_ids, selection.default_company_id) == ([A], None, A)

  def test_returns_null_when_nothing_valid_was_ticked(self) -> None:
    assert resolve_company_selection([], MEMBERSHIPS, A) is None
    assert resolve_company_selection(["99999999-9999-4999-8999-999999999999"], MEMBERSHIPS, A) is None

  def test_keeps_every_company_as_a_list_when_one_is_read_only(self) -> None:
    selection = resolve_company_selection([A, B, C], MEMBERSHIPS, A, [C])
    assert selection is not None
    assert (selection.company_ids, selection.read_only_company_ids, selection.default_company_id) == ([A, B, C], [C], A)

  def test_orders_read_only_companies_by_the_picker_and_ignores_ones_that_are_not_selected(self) -> None:
    selection = resolve_company_selection([C, A], MEMBERSHIPS, A, [C, B, A, "not-a-uuid"])
    assert selection is not None
    assert (selection.company_ids, selection.read_only_company_ids, selection.default_company_id) == ([A, C], [A, C], A)


class TestParseCompanyAccessChoices:
  def test_splits_the_consent_values_into_selected_and_read_only_companies(self) -> None:
    assert parse_company_access_choices([f"{A}:write", f"{B}:read", f"{C}:none"]) == ([A, B], [B])

  def test_drops_malformed_values_and_unknown_levels(self) -> None:
    assert parse_company_access_choices([f"{A}:admin", "not-a-uuid:write", B, 42, None, ":read", f"{C}:read"]) == ([C], [C])

  def test_lets_the_most_restrictive_choice_win_when_a_company_appears_twice(self) -> None:
    assert parse_company_access_choices([f"{A}:write", f"{A}:read"]) == ([A], [A])
    assert parse_company_access_choices([f"{B}:read", f"{B}:none", f"{B}:write"]) == ([], [])

  def test_treats_an_upper_case_id_as_the_same_company(self) -> None:
    upper = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"
    assert parse_company_access_choices([f"{upper}:write", f"{upper.lower()}:read"]) == ([upper.lower()], [upper.lower()])
