"""Port of tests/pg/account-vat-treatment-reconciliation.pg.test.ts (migration
20260914144843_reconcile_account_vat_treatment_oss).

The migration repaired staging schemas that still had the pre-OSS CHECK although 20260822093000 was recorded as applied.
Fortknox starts from one baseline, so there is no drifted schema to repair and the TS's replay over a legacy table has no
counterpart. What stays is its outcome on the real chart_of_accounts: the constraint meets the repair's own "already in
place" test (validated, with 'oss'), and the treatments are restricted by account class.
"""

import pytest
from api.tests.fixtures.pg import refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CONSTRAINT = "chart_of_accounts_default_vat_treatment_check"


class TestAccountVatConstraintReconciliation:
  async def test_the_schema_supports_oss_and_preserves_the_class_restrictions(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    in_place = await scalar(
      session,
      """
      SELECT count(*) FROM pg_constraint
       WHERE conrelid = 'public.chart_of_accounts'::regclass AND conname = :name AND convalidated
         AND position('''oss''::text' IN pg_get_constraintdef(oid)) > 0
      """,
      name=CONSTRAINT,
    )
    assert in_place == 1

    async def insert(number: str, treatment: str | None) -> None:
      await session.execute(
        text("""
          INSERT INTO chart_of_accounts
            (company_id, user_id, account_number, account_name, account_class, account_type, normal_balance, default_vat_treatment)
          VALUES (:c, :u, :number, 'Konto', :class, 'revenue', 'credit', :treatment)
        """),
        {"c": s.company_id, "u": s.user_id, "number": number, "class": int(number[0]), "treatment": treatment},
      )

    accepted: list[tuple[str, str | None]] = [("3901", "oss"), ("3902", "standard_25"), ("4901", "reverse_charge_eu_goods"), ("7901", None)]
    for number, treatment in accepted:
      await insert(number, treatment)
    for number, treatment in [("4902", "oss"), ("1901", "oss"), ("4902", "standard_25"), ("3903", "unknown")]:
      async with refused(session) as refusal:
        await insert(number, treatment)
      assert (refusal.sqlstate, refusal.constraint) == ("23514", CONSTRAINT)

    stored = await scalar(session, "SELECT count(*) FROM chart_of_accounts WHERE company_id = :c", c=s.company_id)
    assert stored == len(accepted)
