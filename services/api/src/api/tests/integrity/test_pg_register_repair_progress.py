"""Port of tests/pg/register-repair-progress.pg.test.ts (register_repair_progress, crm#1436, and
append_register_repair_changed, 20261112192903).

- run: the repair cron keeps one row per company and provider; the append adds cards in one statement, creating the row
  and leaving the cursor and outcome alone (api.common.register_repair, the python_service port); a non-array is
  refused; the provider CHECK holds.
- dropped (PLAN 4.1 step 4): the signed-in-user halves ('refuses ... a signed-in user' and 'is out of reach for a
  signed-in user'). They assert the service_role-only grants; Fortknox has no database roles and every caller of the
  table and the function is the cron, the trusted server path.
"""

import pytest
from api.common.register_repair import RegisterRepairRpcError, append_register_repair_changed
from api.tests.fixtures.pg import refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UPSERT = text("""
  INSERT INTO register_repair_progress (company_id, provider, outcome, counts, changed)
  VALUES (:c, :provider, :outcome, CAST(:counts AS jsonb), CAST(:changed AS jsonb))
  ON CONFLICT (company_id, provider) DO UPDATE SET outcome = excluded.outcome, counts = excluded.counts, changed = excluded.changed
""")


class TestRegisterRepairProgress:
  async def test_keeps_one_row_per_company_and_provider(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await session.execute(UPSERT, {"c": s.company_id, "provider": "fortnox", "outcome": None, "counts": "{}", "changed": "[]"})
    await session.execute(
      UPSERT,
      {
        "c": s.company_id,
        "provider": "fortnox",
        "outcome": "done",
        "counts": '{"private": 1}',
        "changed": '[{"resource": "customers", "id": "x", "kinds": ["private"]}]',
      },
    )
    await session.execute(UPSERT, {"c": s.company_id, "provider": "visma", "outcome": "no_consent", "counts": "{}", "changed": "[]"})
    rows = await session.execute(
      text("SELECT provider, outcome, counts FROM register_repair_progress WHERE company_id = :c ORDER BY provider"), {"c": s.company_id}
    )
    assert [dict(r) for r in rows.mappings()] == [
      {"provider": "fortnox", "outcome": "done", "counts": {"private": 1}},
      {"provider": "visma", "outcome": "no_consent", "counts": {}},
    ]

  async def test_appends_changed_cards_creating_the_row_and_leaves_the_cursor_and_outcome_alone(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    # Before the company has a progress row: the first card creates it.
    await append_register_repair_changed(
      session, s.company_id, "fortnox", [{"resource": "customers", "id": "a", "kinds": ["private"], "was": {"customer_type": "swedish_business"}}]
    )
    # The cron's own progress write never carries `changed`.
    await session.execute(
      text("""
        INSERT INTO register_repair_progress (company_id, provider, next_key, attempts, counts)
        VALUES (:c, 'fortnox', 'customers:42', 1, '{"private": 1}')
        ON CONFLICT (company_id, provider) DO UPDATE SET next_key = excluded.next_key, attempts = excluded.attempts, counts = excluded.counts
      """),
      {"c": s.company_id},
    )
    await append_register_repair_changed(
      session,
      s.company_id,
      "fortnox",
      [{"resource": "suppliers", "id": "b", "kinds": ["terms"]}, {"resource": "suppliers", "id": "c", "kinds": ["currency"]}],
    )
    row = (
      await session.execute(
        text("SELECT next_key, outcome, attempts, counts, changed FROM register_repair_progress WHERE company_id = :c AND provider = 'fortnox'"),
        {"c": s.company_id},
      )
    ).one()
    assert (row.next_key, row.outcome, row.attempts, row.counts) == ("customers:42", None, 1, {"private": 1})
    assert [card["id"] for card in row.changed] == ["a", "b", "c"]
    assert row.changed[0]["was"] == {"customer_type": "swedish_business"}

  async def test_refuses_anything_but_an_array_of_cards(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    with pytest.raises(RegisterRepairRpcError, match="REGISTER_REPAIR_CARDS_NOT_AN_ARRAY"):
      await append_register_repair_changed(session, s.company_id, "fortnox", {"id": "a"})

  async def test_takes_only_the_providers_the_repair_knows(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session) as r:
      await session.execute(text("INSERT INTO register_repair_progress (company_id, provider) VALUES (:c, 'briox')"), {"c": s.company_id})
    assert r.sqlstate == "23514"
