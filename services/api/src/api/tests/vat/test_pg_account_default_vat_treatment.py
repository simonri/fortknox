"""Port of tests/pg/account-default-vat-treatment.pg.test.ts: the class-aware CHECK on
chart_of_accounts.default_vat_treatment.

Not ported as such (1 case): "normalizes values accepted by the predecessor before enforcing classes" replays the one-time
data migrations 20260815150000 to 20260815150300 over legacy rows. Fortknox starts from the schema with the final CHECK
(PLAN 1 Data), so its counterpart holds what they left behind: each legacy combination is refused, and the value one of them
was renamed to is accepted.
"""

import pytest
import pytest_asyncio
from api.tests.fixtures.pg import Seeded, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CHECK = "chart_of_accounts_default_vat_treatment_check"
REVENUE_TREATMENTS = (
  *("standard_25", "reduced_12", "reduced_6", "exempt", "reverse_charge_domestic", "reverse_charge_eu_goods", "reverse_charge_eu_services"),
  *("export_goods", "export_services", "vmb", "rental_voluntary", "oss", "triangulation_eu_goods", None),
)
PURCHASE_TREATMENTS = (
  *("reverse_charge_domestic", "reverse_charge_eu_goods", "reverse_charge_eu_services", "reverse_charge_non_eu_services"),
  *("triangulation_eu_goods", None),
)


class Chart:
  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session = session
    self.seeded = seeded

  async def add(self, *numbers: str) -> None:
    for number in numbers:
      revenue = number[0] == "3"
      await self.session.execute(
        text("""
          INSERT INTO chart_of_accounts
            (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance,
             plan_type, is_system_account)
          VALUES (:u, :c, :number, :name, :class, :group, :type, :balance, 'full_bas', false)
        """),
        {
          "u": self.seeded.user_id,
          "c": self.seeded.company_id,
          "number": number,
          "name": f"Test account {number}",
          "class": int(number[0]),
          "group": number[:2],
          "type": "revenue" if revenue else "expense",
          "balance": "credit" if revenue else "debit",
        },
      )

  async def treat(self, number: str, treatment: str | None) -> None:
    result = await self.session.execute(
      text("UPDATE chart_of_accounts SET default_vat_treatment = :t WHERE company_id = :c AND account_number = :n RETURNING default_vat_treatment"),
      {"t": treatment, "c": self.seeded.company_id, "n": number},
    )
    assert result.scalars().all() == [treatment]

  async def refuses(self, number: str, treatment: str) -> None:
    async with refused(self.session, CHECK):
      await self.treat(number, treatment)


@pytest_asyncio.fixture
async def chart(session: AsyncSession) -> Chart:
  return Chart(session, await seed_company(session))


class TestDefaultVatTreatment:
  async def test_accepts_every_supported_treatment_and_null(self, chart: Chart) -> None:
    await chart.add("3001", "4010")
    for treatment in REVENUE_TREATMENTS:
      await chart.treat("3001", treatment)
    for treatment in PURCHASE_TREATMENTS:
      await chart.treat("4010", treatment)

  async def test_rejects_unknown_treatments(self, chart: Chart) -> None:
    await chart.add("3001")
    await chart.refuses("3001", "unknown")

  async def test_rejects_a_treatment_that_is_incompatible_with_the_account_class(self, chart: Chart) -> None:
    await chart.add("4010")
    await chart.refuses("4010", "standard_25")

  async def test_accepts_oss_only_on_revenue_accounts(self, chart: Chart) -> None:
    await chart.add("3106", "4010")
    await chart.treat("3106", "oss")
    await chart.refuses("4010", "oss")

  async def test_accepts_triangulation_on_both_sides(self, chart: Chart) -> None:
    # Unlike oss, this one is legal on revenue AND purchases: the middleman declares the purchase in ruta 37 and the onward
    # sale in ruta 38, so a constraint that allowed only one side would block half the trade.
    await chart.add("3107", "4512")
    await chart.treat("3107", "triangulation_eu_goods")
    await chart.treat("4512", "triangulation_eu_goods")

  async def test_refuses_what_the_predecessor_accepted_and_the_migrations_normalized(self, chart: Chart) -> None:
    await chart.add("1010", "4010", "4011", "4012")
    await chart.refuses("1010", "standard_25")
    await chart.refuses("4010", "export_services")
    await chart.treat("4010", "reverse_charge_non_eu_services")
    await chart.refuses("4011", "export_goods")
    await chart.refuses("4012", "standard_25")
