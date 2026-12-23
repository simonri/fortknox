"""Port of tests/pg/fiscal-period-frameworks.pg.test.ts (migration 20261030040201, BFNAR 2012:4): the K2/K3 framework per
räkenskapsår. It lives in its own table, so closed and locked years keep their value without a write to fiscal_periods;
every change goes through set_fiscal_period_framework, which refuses closed or locked years and years with a locked
årsredovisning, and applies the K3 to K2 rules. The seed and legal-form triggers are the database's.

The RPCs are Python (api.bookkeeping.fiscal_period_frameworks, api.companies.entity_type_change), called with the acting
user, who must be an owner or admin: the service role's door is the same call. Differences from the TS:
- fiscal_period_framework_evidence is inlined where the RPC starts a year that has no row, after its refusals of closed
  years and of locked årsredovisningar. Only its company default answer can be reached there, so that half of the
  backfill case runs; the annual_report answer and the function's 42501 have no counterpart.
- The members-only read is the CompanyScoped hook (PLAN 4.2), and the refused direct UPDATE was a Supabase grant.
- The user who elected K3 before the legal-form correction is an admin of the company, where the TS's was an outsider
  the service role vouched for.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import fiscal_period_frameworks
from api.companies.entity_type import ENTITY_TYPES, supports_accounting_framework
from api.companies.entity_type_change import correct_company_entity_type
from api.companies.scoping import company_scope
from api.models.bookkeeping import FiscalPeriodFramework
from api.tests.banking.pg_world import rows
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_fiscal_period, insert_user, scalar
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REASON = "Verksamheten har minskat."


class Company:
  def __init__(self, session: AsyncSession, owner_id: UUID, company_id: UUID) -> None:
    self.session, self.owner_id, self.company_id = session, owner_id, company_id

  async def execute(self, sql: str, **params: Any) -> None:
    await self.session.execute(text(sql), {"c": self.company_id, "u": self.owner_id, **params})

  async def year(self, y: int, *, is_closed: bool = False) -> UUID:
    return await insert_fiscal_period(
      self.session, self.owner_id, self.company_id, name=str(y), period_start=date(y, 1, 1), period_end=date(y, 12, 31), is_closed=is_closed
    )

  async def version(self, period_id: UUID, framework: str, status: str = "signed") -> None:
    await self.execute(
      """
      INSERT INTO annual_report_versions
        (company_id, fiscal_period_id, user_id, version_number, schema_version, framework,
         status, report_data, content_hash, validation_summary, finalized_at, finalized_by)
      VALUES (:c, :p, :u, 1, '1.0', :f, :s, '{}'::jsonb, repeat('1', 64), '{}'::jsonb,
              CASE WHEN :draft THEN NULL ELSE now() END, CASE WHEN :draft THEN NULL ELSE CAST(:u AS uuid) END)
      """,
      p=period_id,
      f=framework,
      s=status,
      draft=status == "draft",
    )

  async def lock_through(self, day: date) -> None:
    await self.execute(
      """
      INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, :d)
      ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through
      """,
      d=day,
    )

  async def set(self, period_id: UUID, framework: str, *, as_: UUID | None = None, **answers: Any) -> dict[str, Any]:
    actor = as_ or self.owner_id
    async with as_user(self.session, actor, self.company_id):
      return await fiscal_period_frameworks.set_fiscal_period_framework(
        self.session, company_id=self.company_id, fiscal_period_id=period_id, framework=framework, user_id=actor, **answers
      )

  async def refusal(self, period_id: UUID, framework: str, **answers: Any) -> str:
    result = await self.set(period_id, framework, **answers)
    assert result["ok"] is False, result
    return str(result["code"])

  async def row(self, period_id: UUID) -> dict[str, Any]:
    [found] = await rows(
      self.session,
      """
      SELECT framework, source, previous_framework, change_reason, previously_applied_k2, special_reasons_confirmed,
             stated_previous_year_framework, user_id
        FROM fiscal_period_frameworks WHERE fiscal_period_id = :p
      """,
      p=period_id,
    )
    return found

  async def framework(self, period_id: UUID) -> tuple[str, str]:
    found = await self.row(period_id)
    return found["framework"], found["source"]


async def seed(session: AsyncSession, framework: str = "k2", entity_type: str = "aktiebolag") -> Company:
  owner_id = await insert_user(session)
  company_id = await insert_company(session, owner_id, entity_type=entity_type)
  await insert_company_member(session, company_id, owner_id)
  company = Company(session, owner_id, company_id)
  await company.execute("UPDATE companies SET accounting_framework = :f WHERE id = :c", f=framework)
  return company


def includes(result: dict[str, Any], **expected: Any) -> None:
  assert {key: result.get(key) for key in expected} == expected


class TestFiscalPeriodFrameworks:
  async def test_seeds_a_new_year_from_the_company_default_and_the_next_year_from_the_year_before(self, session: AsyncSession) -> None:
    company = await seed(session, "k3")
    y2025 = await company.year(2025)
    assert await company.framework(y2025) == ("k3", "company_default")
    # The company default changing later does not touch the year, and the next year follows the year before it.
    await company.execute("UPDATE companies SET accounting_framework = 'k2' WHERE id = :c")
    y2026 = await company.year(2026)
    assert (await company.framework(y2025))[0] == "k3"
    # It follows a year that is only a default, so it is only a default too.
    assert await company.framework(y2026) == ("k3", "company_default")
    includes(await company.set(y2026, "k3"), ok=True)
    assert await company.framework(y2026) == ("k3", "election")
    y2027 = await company.year(2027)
    assert await company.framework(y2027) == ("k3", "previous_year")

  async def test_a_year_without_a_row_starts_from_the_company_default_whatever_a_draft_arsredovisning_says(self, session: AsyncSession) -> None:
    company = await seed(session, "k3")
    y2025 = await company.year(2025)
    await company.version(y2025, "k2", "draft")
    await company.execute("DELETE FROM fiscal_period_frameworks WHERE fiscal_period_id = :p", p=y2025)

    # Refused on the way, so the row is left as it was started.
    assert await company.refusal(y2025, "k2") == "FRAMEWORK_PREVIOUS_YEAR_UNKNOWN"
    assert await company.framework(y2025) == ("k3", "company_default")

  async def test_members_read_the_rows_and_another_company_does_not(self, session: AsyncSession) -> None:
    company, outsider = await seed(session), await seed(session)
    y2026 = await company.year(2026)
    read = select(FiscalPeriodFramework.framework).where(FiscalPeriodFramework.fiscal_period_id == y2026)
    async with company_scope(session, company.owner_id, company.company_id):
      assert (await session.execute(read)).scalars().all() == ["k2"]
    async with company_scope(session, outsider.owner_id, outsider.company_id):
      assert (await session.execute(read)).scalars().all() == []

  async def test_switches_an_open_year_to_k3_cascades_to_the_years_that_followed_it_and_moves_the_company_default(self, session: AsyncSession) -> None:
    company = await seed(session, "k2")
    y2025 = await company.year(2025, is_closed=True)
    y2026 = await company.year(2026)
    y2027 = await company.year(2027)
    result = await company.set(y2026, "k3")
    includes(result, ok=True, changed=True, framework="k3", previous_framework="k2", company_framework="k3", cascaded_period_ids=[str(y2027)])
    # The closed year is history and keeps K2.
    assert (await company.framework(y2025))[0] == "k2"
    assert await company.framework(y2026) == ("k3", "election")
    assert await company.framework(y2027) == ("k3", "previous_year")
    assert await scalar(session, "SELECT accounting_framework FROM companies WHERE id = :c", c=company.company_id) == "k3"
    audited = await scalar(
      session,
      "SELECT count(*) FROM audit_log WHERE table_name = 'fiscal_period_frameworks' AND action = 'UPDATE' AND company_id = :c",
      c=company.company_id,
    )
    assert audited >= 2

  async def test_refuses_a_closed_year_a_locked_year_and_a_year_whose_bookkeeping_is_locked_through_its_end(self, session: AsyncSession) -> None:
    company = await seed(session, "k2")
    closed = await company.year(2024, is_closed=True)
    locked = await company.year(2025)
    await company.execute("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p", p=locked)
    open_year = await company.year(2026)
    for period_id in (closed, locked):
      assert await company.refusal(period_id, "k3") == "FRAMEWORK_PERIOD_CLOSED"
    await company.lock_through(date(2026, 12, 31))
    assert await company.refusal(open_year, "k3") == "FRAMEWORK_PERIOD_CLOSED"
    assert (await company.framework(closed))[0] == "k2"

  async def test_refuses_a_year_whose_arsredovisning_version_is_locked_for_signing(self, session: AsyncSession) -> None:
    company = await seed(session, "k2")
    y2026 = await company.year(2026)
    await company.version(y2026, "k2", "ready_for_signature")
    assert await company.refusal(y2026, "k3") == "FRAMEWORK_REPORT_LOCKED"

  async def test_a_switch_from_k3_to_k2_needs_reasons_an_answer_about_earlier_k2_and_sarskilda_skal_after_earlier_k2(self, session: AsyncSession) -> None:
    company = await seed(session, "k3")
    y2025 = await company.year(2025, is_closed=True)
    y2026 = await company.year(2026)
    assert await company.framework(y2025) == ("k3", "company_default")
    # 2025 is K3 only by the company default: the previous årsredovisning's framework must be stated first.
    assert await company.refusal(y2026, "k2") == "FRAMEWORK_PREVIOUS_YEAR_UNKNOWN"
    # "No previous årsredovisning" contradicts the 2025 year in the books.
    assert await company.refusal(y2026, "k2", previous_year_framework="none") == "FRAMEWORK_INVALID"
    stated: dict[str, Any] = {"previous_year_framework": "k3"}
    assert await company.refusal(y2026, "k2", **stated) == "FRAMEWORK_REASON_REQUIRED"
    assert await company.refusal(y2026, "k2", **stated, change_reason="  ") == "FRAMEWORK_REASON_REQUIRED"
    stated["change_reason"] = REASON
    assert await company.refusal(y2026, "k2", **stated) == "FRAMEWORK_PREVIOUS_K2_UNKNOWN"
    stated["previously_applied_k2"] = True
    assert await company.refusal(y2026, "k2", **stated) == "FRAMEWORK_SPECIAL_REASONS_REQUIRED"
    stated["special_reasons_confirmed"] = True
    # A dry run checks and writes nothing.
    includes(await company.set(y2026, "k2", **stated, dry_run=True), ok=True, dry_run=True, k3_to_k2=True, previous_year_basis="k3")
    assert (await company.framework(y2026))[0] == "k3"

    includes(await company.set(y2026, "k2", **stated), ok=True, changed=True, k3_to_k2=True)
    includes(
      await company.row(y2026),
      framework="k2",
      change_reason=REASON,
      previously_applied_k2=True,
      special_reasons_confirmed=True,
      stated_previous_year_framework="k3",
    )
    # Back to K3 (always allowed): the K2 reasons no longer apply.
    includes(await company.set(y2026, "k3"), ok=True)
    assert (await company.row(y2026))["change_reason"] is None

  async def test_judges_a_switch_year_over_year_and_derives_earlier_k2_from_an_elected_earlier_year(self, session: AsyncSession) -> None:
    company = await seed(session, "k2")
    y2024 = await company.year(2024)
    y2025 = await company.year(2025)
    y2026 = await company.year(2026)
    includes(await company.set(y2026, "k3"), ok=True)
    # 2025 is K2 only by default, so it is asked; stated K2, 2026 never left K3 year over year: no reasons are asked.
    assert await company.refusal(y2026, "k2") == "FRAMEWORK_PREVIOUS_YEAR_UNKNOWN"
    includes(await company.set(y2026, "k2", previous_year_framework="k2"), ok=True, k3_to_k2=False)
    # 2026 is an election now, so it does not follow 2025: elect it K3 too.
    includes(await company.set(y2024, "k2"), ok=True)
    includes(await company.set(y2025, "k3"), ok=True)
    includes(await company.set(y2026, "k3"), ok=True)
    # The elected K2 of 2024 means särskilda skäl whatever the caller says about earlier K2.
    assert await company.refusal(y2026, "k2", change_reason="Skäl.", previously_applied_k2=False) == "FRAMEWORK_SPECIAL_REASONS_REQUIRED"

  async def test_refuses_a_member_who_is_not_owner_or_admin_and_a_company_the_caller_does_not_belong_to(self, session: AsyncSession) -> None:
    company = await seed(session, "k2")
    y2026 = await company.year(2026)
    member = await insert_user(session)
    await insert_company_member(session, company.company_id, member, "member")
    assert await company.refusal(y2026, "k3", as_=member) == "FRAMEWORK_FORBIDDEN"
    other = await seed(session, "k2")
    assert await company.refusal(y2026, "k3", as_=other.owner_id) == "FRAMEWORK_FORBIDDEN"
    # Its own company, another company's year.
    assert await other.refusal(y2026, "k3") == "FRAMEWORK_PERIOD_NOT_FOUND"

  async def test_a_backend_caller_writes_with_the_acting_user_recorded(self, session: AsyncSession) -> None:
    company = await seed(session, "k2")
    y2026 = await company.year(2026)
    result = await fiscal_period_frameworks.set_fiscal_period_framework(
      session, company_id=company.company_id, fiscal_period_id=y2026, framework="k3", user_id=company.owner_id
    )
    includes(result, ok=True, changed=True)
    includes(await company.row(y2026), framework="k3", source="election", user_id=company.owner_id)

  async def test_a_legal_form_correction_moves_the_open_years_with_the_form_and_closed_years_keep_theirs(self, session: AsyncSession) -> None:
    company = await seed(session, "k3")
    y2025 = await company.year(2025, is_closed=True)
    y2026 = await company.year(2026)
    await company.execute("UPDATE companies SET entity_type = 'ekonomisk_forening', accounting_framework = 'k2' WHERE id = :c")
    assert (await company.framework(y2025))[0] == "k3"
    includes(await company.row(y2026), framework="k2", source="company_default", previous_framework="k3")

  async def test_a_company_that_filed_k2_and_later_set_k3_is_not_told_it_leaves_k3(self, session: AsyncSession) -> None:
    company = await seed(session, "k3")
    y2025 = await company.year(2025, is_closed=True)
    y2026 = await company.year(2026)
    await company.version(y2025, "k2")
    # As the backfill took 2025 from its signed version.
    await company.execute("UPDATE fiscal_period_frameworks SET framework = 'k2', source = 'annual_report' WHERE fiscal_period_id = :p", p=y2025)
    includes(await company.set(y2026, "k2"), ok=True, k3_to_k2=False, previous_year_basis="k2")
    includes(await company.row(y2026), framework="k2", change_reason=None, stated_previous_year_framework=None)

  async def test_asks_for_the_previous_arsredovisning_of_a_first_year_leaving_k3_and_takes_none_when_there_is_no_year_before(
    self, session: AsyncSession
  ) -> None:
    company = await seed(session, "k3")
    y2026 = await company.year(2026)
    assert await company.refusal(y2026, "k2") == "FRAMEWORK_PREVIOUS_YEAR_UNKNOWN"
    includes(await company.set(y2026, "k2", previous_year_framework="none"), ok=True, k3_to_k2=False)
    includes(await company.row(y2026), framework="k2", stated_previous_year_framework="none")

  @pytest.mark.parametrize("entity_type", ENTITY_TYPES)
  async def test_refuses_k3_for_every_legal_form_whose_profile_does_not_offer_it(self, session: AsyncSession, entity_type: Any) -> None:
    company = await seed(session, "k2", entity_type)
    result = await company.set(await company.year(2026), "k3")
    if supports_accounting_framework(entity_type, "K3"):
      includes(result, ok=True)
    else:
      includes(result, ok=False, code="FRAMEWORK_FORM_UNSUPPORTED")

  @pytest.mark.skipif("bostadsrattsforening" not in ENTITY_TYPES, reason="the bostadsrättsförening arrives later (ENTITY_TYPES and the CHECK)")
  async def test_refuses_k2_for_a_bostadsrattsforening_in_a_year_bfnar_2025_2_applies_to_not_in_an_earlier_one(self, session: AsyncSession) -> None:
    company = await seed(session, "k3", "bostadsrattsforening")
    y2025 = await company.year(2025)
    y2026 = await company.year(2026)
    includes(await company.set(y2026, "k3"), ok=True)
    assert await company.refusal(y2026, "k2", previous_year_framework="k2") == "FRAMEWORK_K2_NOT_ALLOWED"
    includes(await company.set(y2025, "k2", previous_year_framework="none"), ok=True)

  async def test_a_legal_form_correction_leaves_a_year_locked_through_its_end_and_records_who_changed_the_form(self, session: AsyncSession) -> None:
    company = await seed(session, "k3")
    y2025 = await company.year(2025)
    y2026 = await company.year(2026)
    elector = await insert_user(session)
    await insert_company_member(session, company.company_id, elector, "admin")
    includes(await company.set(y2026, "k3", as_=elector), ok=True)
    includes(await company.row(y2026), source="election", user_id=elector)
    await company.lock_through(date(2025, 12, 31))
    async with as_user(session, company.owner_id, company.company_id):
      includes(await correct_company_entity_type(session, company.owner_id, company.company_id, "ekonomisk_forening", "k2"), ok=True)
    # 2025's bookkeeping is locked through its last day: it keeps K3, as set_fiscal_period_framework would refuse it.
    assert (await company.framework(y2025))[0] == "k3"
    # 2026 follows the form, attributed to the owner who changed it, not to the user who elected K3.
    includes(await company.row(y2026), framework="k2", source="company_default", user_id=company.owner_id)
    audit = await rows(
      session,
      """
      SELECT a.user_id FROM audit_log a JOIN fiscal_period_frameworks f ON f.id = a.record_id
       WHERE a.table_name = 'fiscal_period_frameworks' AND a.action = 'UPDATE'
         AND f.fiscal_period_id = :p AND a.new_state->>'source' = 'company_default'
      """,
      p=y2026,
    )
    assert [entry["user_id"] for entry in audit] == [company.owner_id]
