"""Port of tests/pg/skattekonto-rules-{f-skatt-2518,penalty-first,rot-rut-kvittning,slutlig-skatt}.pg.test.ts: the
system seeds of skattekonto_rules after migrations 20261018132300, 20261027190100, 20261120002600 and 20261121133000.

`first_seed` is the resolver's own walk (matchSkattekontoRule in Accounted's skattekonto-booking.ts, skatteverket.api.04):
active rules by priority then id, a rule matches when any comma-separated lowercase pattern is a substring of the text.

The migrations' statements are the `seed.skattekonto_rules_*` blocks of revision 0007_platform_schema_02, so a replay runs
that block. A system seed has no company, and the CompanyScoped hook hides it from a scoped ORM query: like mapping_rules,
skattekonto_rules are read with SQL (`company_id = :c OR company_id IS NULL`), which is what the two 'every company reads'
cases do as a member.
"""

from pathlib import Path
from typing import Any

import api
import pytest
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.sql import read_statements
from api.models.tax import SkattekontoRule
from api.tests.fixtures.pg import Seeded, as_user, refused, seed_company
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SEED = Path(api.__file__).parents[2] / "migrations" / "baseline" / "0007_platform_schema_02_seed.sql"

FIRST_SEED = text("""
  SELECT r.counter_account, r.counter_account_ef, r.label
    FROM skattekonto_rules r
   WHERE r.company_id IS NULL
     AND r.active
     AND EXISTS (
       SELECT 1 FROM unnest(string_to_array(r.pattern, ',')) AS p(part)
        WHERE length(trim(p.part)) > 0
          AND position(lower(trim(p.part)) IN lower(:text)) > 0
     )
   ORDER BY r.priority, r.id
   LIMIT 1
""")


async def first_seed(session: AsyncSession, transaction_text: str) -> tuple[str, str | None, str] | None:
  """(counter_account, counter_account_ef, label) of the seed that takes the text."""
  row = (await session.execute(FIRST_SEED, {"text": transaction_text})).one_or_none()
  return (row.counter_account, row.counter_account_ef, row.label) if row else None


async def first_account(session: AsyncSession, transaction_text: str) -> str | None:
  seed = await first_seed(session, transaction_text)
  return seed[0] if seed else None


async def seeds(session: AsyncSession, columns: str, where: str) -> list[tuple[Any, ...]]:
  rows = await session.execute(text(f"SELECT {columns} FROM skattekonto_rules WHERE company_id IS NULL AND {where}"))
  return [tuple(row) for row in rows]


async def replay(session: AsyncSession, name: str) -> None:
  [statement] = [sql for _, block, sql in read_statements(SEED) if block == f"seed.skattekonto_rules_{name}"]
  await session.execute(text(statement))


class TestPreliminarskattSeedOn2518:
  PRELIMINARY = ("counter_account, counter_account_ef", "pattern LIKE '%preliminärskatt%'")

  async def test_proposes_2518_for_a_legal_person_and_keeps_2013_for_an_enskild_firma(self, session: AsyncSession) -> None:
    assert await seeds(session, *self.PRELIMINARY) == [("2518", "2013")]

  async def test_is_idempotent_a_replay_leaves_the_seed_unchanged(self, session: AsyncSession) -> None:
    await replay(session, "f_skatt_2518")
    assert await seeds(session, *self.PRELIMINARY) == [("2518", "2013")]


class TestPenaltyAheadOfTheTaxRules:
  async def test_books_a_late_fee_named_after_the_moms_declaration_on_6992_not_2650(self, session: AsyncSession) -> None:
    assert await first_account(session, "Förs.avgift moms/arbetsgivardeklaration") == "6992"

  @pytest.mark.parametrize(
    "transaction_text",
    ["Skattetillägg moms jul 2026", "Skattetillägg arbetsgivaravgift mars 2026", "Förseningsavgift periodisk sammanställning"],
  )
  async def test_books_a_skattetillagg_on_6992_whichever_tax_it_names(self, session: AsyncSession, transaction_text: str) -> None:
    assert await first_account(session, transaction_text) == "6992"

  @pytest.mark.parametrize(
    ("transaction_text", "account"),
    [
      ("Moms jul 2026", "2650"),
      ("Skönsbeskattning moms sept 2026", "2650"),
      ("Arbetsgivaravgift sept 2026", "2731"),
      ("Avdragen skatt sept 2026", "2710"),
      ("Debiterad preliminärskatt", "2518"),
      ("Inbetalning bokförd 260912", "__PRIMARY_SEK__"),
      ("Kvittning av utbetalning för rot- och rutarbeten", "1513"),
      ("Kostnadsränta", "8423"),
    ],
  )
  async def test_leaves_the_plain_tax_and_payment_rows_on_their_own_rules(self, session: AsyncSession, transaction_text: str, account: str) -> None:
    assert await first_account(session, transaction_text) == account

  async def test_is_idempotent_a_replay_leaves_one_penalty_seed_at_priority_15(self, session: AsyncSession) -> None:
    await replay(session, "penalty_first")
    assert await seeds(session, "priority, pattern", "counter_account = '6992'") == [(15, "skattetillägg,förseningsavgift,förs.avgift")]


class TestRotRutKvittning:
  KVITTNING = "pattern LIKE 'kvittning av utbetalning för rot%'"

  async def test_sends_the_kvittning_to_the_1513_receivable_ahead_of_the_generic_payout_rule(self, session: AsyncSession) -> None:
    seed = await first_seed(session, "Kvittning av utbetalning för rot- och rutarbeten")
    assert seed == ("1513", None, "Rot/rut-utbetalning kvittad på skattekontot")

  async def test_keeps_an_ordinary_payout_and_a_returned_payout_on_the_primary_bank_account(self, session: AsyncSession) -> None:
    assert await first_account(session, "Utbetalning") == "__PRIMARY_SEK__"
    assert await first_account(session, "Återsänd utbetalning från bank") == "__PRIMARY_SEK__"

  async def test_matches_nothing_for_a_private_buyers_preliminar_skattereduktion(self, session: AsyncSession) -> None:
    assert await first_seed(session, "Preliminär skattereduktion för rot/rut/grön teknik") is None

  async def test_leaves_the_other_seeds_as_they_were(self, session: AsyncSession) -> None:
    assert await first_account(session, "Arbetsgivaravgift sept 2026") == "2731"
    assert await first_account(session, "Moms jul 2026") == "2650"

  async def test_is_a_system_seed_every_company_reads(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with as_user(session, s.user_id, s.company_id):
      assert await seeds(session, "counter_account, priority", self.KVITTNING) == [("1513", 5)]

  async def test_is_idempotent_a_replay_adds_no_second_rule(self, session: AsyncSession) -> None:
    await replay(session, "rot_rut_kvittning")
    assert await seeds(session, "count(*)", self.KVITTNING) == [(1,)]


class TestSlutligSkatt:
  async def test_books_slutlig_skatt_against_2512_in_an_aktiebolag_and_2013_in_an_enskild_firma(self, session: AsyncSession) -> None:
    assert await first_seed(session, "Slutlig skatt") == ("2512", "2013", "Slutlig skatt")
    assert await first_account(session, "Omräkning slutlig skatt") == "2512"

  async def test_leaves_the_preliminarskatt_credit_that_comes_with_the_beslut_on_the_preliminarskatt_seed(self, session: AsyncSession) -> None:
    seed = await first_seed(session, "Beslut 20260615 Debiterad preliminärskatt")
    assert seed is not None
    assert seed[2] == "Preliminär skatt"

  async def test_sends_a_penalty_on_the_slutlig_skatt_to_the_penalty_seed_first(self, session: AsyncSession) -> None:
    assert await first_account(session, "Skattetillägg slutlig skatt") == "6992"

  async def test_is_a_system_seed_every_company_reads(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with as_user(session, s.user_id, s.company_id):
      assert await seeds(session, "counter_account, priority", "pattern = 'slutlig skatt'") == [("2512", 20)]

  async def test_is_idempotent_a_replay_adds_no_second_rule(self, session: AsyncSession) -> None:
    await replay(session, "slutlig_skatt")
    assert await seeds(session, "count(*)", "pattern = 'slutlig skatt'") == [(1,)]


class TestTenancy:
  """The four policies: a company's own rules are its own, and the system seeds are nobody's to change."""

  COMPANY_RULE = text("INSERT INTO skattekonto_rules (company_id, priority, pattern, counter_account) VALUES (:c, 1, 'egen regel', '6991')")

  async def _two_companies_with_a_rule(self, session: AsyncSession) -> tuple[Seeded, Seeded]:
    a, b = await seed_company(session), await seed_company(session)
    for seeded in (a, b):
      await session.execute(self.COMPANY_RULE, {"c": seeded.company_id})
    return a, b

  async def test_a_member_reads_their_companys_rules_not_another_companys(self, session: AsyncSession) -> None:
    a, _ = await self._two_companies_with_a_rule(session)
    async with company_scope(session, a.user_id, a.company_id):
      assert (await session.execute(select(SkattekontoRule.company_id))).scalars().all() == [a.company_id]

  async def test_a_member_writes_a_rule_for_their_own_company_only(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    async with company_scope(session, a.user_id, a.company_id):
      await session.execute(self.COMPANY_RULE, {"c": a.company_id})
      async with refused(session, "row-level security"):
        await session.execute(self.COMPANY_RULE, {"c": b.company_id})
      with pytest.raises(CrossTenantWriteError):
        async with session.begin_nested():
          session.add(SkattekontoRule(company_id=None, priority=1, pattern="systemregel", counter_account="6991"))

  async def test_an_update_or_delete_leaves_other_companies_rules_and_the_system_seeds(self, session: AsyncSession) -> None:
    a, b = await self._two_companies_with_a_rule(session)
    others = text("SELECT id, active FROM skattekonto_rules WHERE company_id IS DISTINCT FROM :a ORDER BY id")
    before = (await session.execute(others, {"a": a.company_id})).all()
    assert len(before) > 1
    async with company_scope(session, a.user_id, a.company_id):
      for statement in (update(SkattekontoRule).values(active=False), delete(SkattekontoRule)):
        changed = await session.execute(statement.execution_options(synchronize_session=False))
        assert changed.rowcount == 1  # type: ignore[attr-defined]
    assert (await session.execute(others, {"a": a.company_id})).all() == before
