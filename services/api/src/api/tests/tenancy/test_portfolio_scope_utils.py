"""Port of src/lib/portfolio/__tests__/scope-utils.test.ts (14 cases; 11 ported, 3 dropped).

Dropped: the three pickEmbedded cases. pickEmbedded normalised PostgREST's single-row FK embed (object or array);
the scope reads are SQL joins here, so there is no embed to normalise (PLAN 6.1, Supabase plumbing). The Swedish
sort runs on the database's ICU collation, so its cases take a session.
"""

from dataclasses import dataclass

import pytest
from api.teams.portfolio import CappedCompanies, cap_companies, exclude_companies, normalize_company_id, select_explicit_companies, sort_companies_by_name
from sqlalchemy.ext.asyncio import AsyncSession

A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
C = "33333333-3333-4333-8333-333333333333"


@dataclass(frozen=True)
class Company:
  company_id: str
  name: str


class TestNormalizeCompanyId:
  def test_lower_cases_and_trims_a_uuid_shaped_id(self) -> None:
    assert normalize_company_id(f"  {A.upper()} ") == A

  def test_returns_none_for_anything_that_is_not_uuid_shaped(self) -> None:
    assert normalize_company_id("acme") is None
    assert normalize_company_id("") is None
    assert normalize_company_id("1111-2222") is None


class TestSelectExplicitCompanies:
  accessible = {A: Company(A, "Alpha"), B: Company(B, "Beta")}

  def test_keeps_the_requested_order_and_drops_repeats(self) -> None:
    selected, unresolved = select_explicit_companies([B, A, B], self.accessible)
    assert [c.company_id for c in selected] == [B, A]
    assert unresolved == []

  def test_reports_ids_that_are_not_accessible_malformed_ids_included(self) -> None:
    selected, unresolved = select_explicit_companies([A, C, "not-a-uuid"], self.accessible)
    assert [c.company_id for c in selected] == [A]
    assert unresolved == [C, "not-a-uuid"]

  def test_matches_ids_case_insensitively_and_skips_empty_fragments(self) -> None:
    selected, unresolved = select_explicit_companies(["", "  ", A.upper(), f" {B} "], self.accessible)
    assert [c.company_id for c in selected] == [A, B]
    assert unresolved == []


class TestExcludeCompanies:
  companies = [Company(A, "Alpha"), Company(B, "Beta"), Company(C, "Gamma")]

  def test_returns_a_copy_when_nothing_is_excluded(self) -> None:
    out = exclude_companies(self.companies, None)
    assert out == self.companies
    assert out is not self.companies
    assert exclude_companies(self.companies, []) == self.companies

  def test_removes_the_excluded_ids_regardless_of_case(self) -> None:
    assert [c.company_id for c in exclude_companies(self.companies, [B.upper(), f" {C} "])] == [A]


@pytest.mark.asyncio
class TestSortCompaniesByName:
  async def test_sorts_by_name_with_swedish_collation(self, session: AsyncSession) -> None:
    ordered = await sort_companies_by_name(session, [Company(A, "Örebro Bygg"), Company(B, "Zeta AB"), Company(C, "Ängen")])
    assert [c.name for c in ordered] == ["Zeta AB", "Ängen", "Örebro Bygg"]

  async def test_breaks_name_ties_on_the_id_and_leaves_the_input_untouched(self, session: AsyncSession) -> None:
    given = [Company(B, "Same"), Company(A, "Same")]
    ordered = await sort_companies_by_name(session, given)
    assert [c.company_id for c in ordered] == [A, B]
    assert [c.company_id for c in given] == [B, A]


class TestCapCompanies:
  companies = [Company(A, "Alpha"), Company(B, "Beta"), Company(C, "Gamma")]

  def test_passes_through_at_or_under_the_cap(self) -> None:
    assert cap_companies(self.companies, 3) == CappedCompanies(self.companies, False, [])
    assert cap_companies(self.companies, 10).truncated is False

  def test_cuts_at_the_cap_and_lists_the_remaining_ids_in_order(self) -> None:
    assert cap_companies(self.companies, 2) == CappedCompanies(self.companies[:2], True, [C])
