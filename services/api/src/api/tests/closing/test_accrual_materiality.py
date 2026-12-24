"""src/lib/bokslut/accruals/__tests__/materiality.test.ts: the accrual relief by the rules that apply to the company
and the year: K2 2.4/2.4A (BFNAR 2016:10, 7 000 kr from BFNAR 2025:2), K3 none, the förenklat årsbokslut forms (K1)
5 000 kr."""

from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from api.closing import repository
from api.closing.accruals.materiality import AccrualMateriality, accounting_framework_for_year, accrual_materiality, bfnar_2025_2_applies
from api.common.shared_types import AccountingFramework, EntityType
from api.models.user import User
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.parametrize(
  ("start", "end", "applies"),
  [
    ("2025-01-01", "2025-12-31", False),
    ("2025-07-01", "2026-06-30", False),
    ("2026-01-01", "2026-12-31", True),
    ("2026-05-01", "2027-04-30", True),
    # A förlängt first year beginning after 2025-06-30 that ends 2026-12-31 or later.
    ("2025-09-01", "2026-12-31", True),
    ("2025-07-01", "2026-12-31", True),
    # A shortened year that ends before the transition rule's date.
    ("2026-01-01", "2026-06-30", True),
    # Begins after 2025-06-30 but ends before 2026-12-31: old rules.
    ("2025-09-01", "2026-08-31", False),
  ],
)
def test_bfnar_2025_2_transition_rule_1(start: str, end: str, applies: bool) -> None:
  assert bfnar_2025_2_applies(start, end) is applies


def materiality(entity_type: EntityType | None, framework: AccountingFramework | None, year: int) -> AccrualMateriality:
  return accrual_materiality(entity_type, framework, period_start=f"{year}-01-01", period_end=f"{year}-12-31")


class TestAccrualMateriality:
  def test_k2_forms_5_000_then_7_000(self) -> None:
    assert materiality("aktiebolag", "k2", 2025) == AccrualMateriality("K2", Decimal(5000))
    assert materiality("aktiebolag", "k2", 2026) == AccrualMateriality("K2", Decimal(7000))
    assert materiality("ekonomisk_forening", "k2", 2026) == AccrualMateriality("K2", Decimal(7000))

  @pytest.mark.parametrize("year", [2025, 2026])
  def test_k3_has_no_blanket_limit_in_any_year(self, year: int) -> None:
    assert materiality("aktiebolag", "k3", year) == AccrualMateriality("K3", None)

  @pytest.mark.parametrize("entity_type", ["enskild_firma", "ideell_forening"])
  @pytest.mark.parametrize("year", [2025, 2026, 2027])
  def test_k1_forms_5_000_in_every_year_whatever_the_framework_says(self, entity_type: EntityType, year: int) -> None:
    assert materiality(entity_type, "k2", year) == AccrualMateriality("K1", Decimal(5000))

  def test_an_unknown_form_or_framework_falls_back_to_k2(self) -> None:
    assert materiality(None, None, 2026) == AccrualMateriality("K2", Decimal(7000))


@pytest.mark.asyncio
class TestAccountingFrameworkForYear:
  async def test_reads_the_company_framework(self, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user)
    await session.execute(text("UPDATE companies SET accounting_framework = 'k3' WHERE id = :c"), {"c": company})
    assert await accounting_framework_for_year(session, company, "fp-1") == "k3"

  async def test_returns_none_when_unreadable_or_unknown(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    assert await accounting_framework_for_year(session, uuid4(), "fp-1") is None

    async def unknown(session: AsyncSession, company_id: UUID) -> str:
      return "ifrs"

    monkeypatch.setattr(repository, "company_accounting_framework", unknown)
    assert await accounting_framework_for_year(session, uuid4(), "fp-1") is None

  async def test_a_failed_read_is_none_and_leaves_the_transaction_usable(self, session: AsyncSession) -> None:
    await session.execute(text("ALTER TABLE companies RENAME COLUMN accounting_framework TO accounting_framework_gone"))
    assert await accounting_framework_for_year(session, uuid4(), "fp-1") is None
    assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
