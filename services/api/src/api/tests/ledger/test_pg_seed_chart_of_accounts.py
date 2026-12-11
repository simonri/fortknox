"""Port of the seed_chart_of_accounts pg tests: supabase/migrations/__tests__/seed-chart-of-accounts.pg.test.ts (9 cases),
the seed blocks of ideell-forening-entity-type.pg.test.ts (2 cases) and ekonomisk-forening-foundation.pg.test.ts
(1 case plus 3 parametrizations).

The database function is the Python service api.accounts.service.seed_chart_of_accounts (db_objects python_service),
so `SELECT public.seed_chart_of_accounts($1, $2)` becomes a call to it on the test's session. The per-form totals
pin the whole VALUES table the function inserted (counted from 20261002200000_ekonomisk_forening_foundation.sql).
"""

import re
from typing import Any
from uuid import UUID

import pytest
from api.accounts import service as accounts_service
from api.tests.fixtures.pg import insert_company, insert_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def call_seed(session: AsyncSession, company_id: UUID, entity_type: str) -> None:
  await accounts_service.seed_chart_of_accounts(session, company_id, entity_type)


async def get_accounts(session: AsyncSession, company_id: UUID) -> list[Any]:
  return list(
    (
      await session.execute(
        text("SELECT account_number, account_name, sru_code FROM chart_of_accounts WHERE company_id = :c ORDER BY account_number"),
        {"c": company_id},
      )
    ).all()
  )


async def by_number(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  return {row.account_number: row for row in await get_accounts(session, company_id)}


async def company_of(session: AsyncSession, entity_type: str) -> UUID:
  user_id = await insert_user(session)
  return await insert_company(session, user_id, entity_type=entity_type)


class TestSeedChartOfAccounts:
  async def test_seeds_26xx_vat_accounts_with_bas_correct_labels(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    await call_seed(session, company_id, "aktiebolag")
    accounts = await by_number(session, company_id)

    assert re.search(r"25\s*%", accounts["2611"].account_name)
    assert re.search(r"[Uu]tg.*moms", accounts["2611"].account_name)
    assert re.search(r"12\s*%", accounts["2621"].account_name)
    assert re.search(r"6\s*%", accounts["2631"].account_name)

  async def test_seeds_the_input_vat_account_2641(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    await call_seed(session, company_id, "aktiebolag")
    rows = [row for row in await get_accounts(session, company_id) if row.account_number == "2641"]
    assert len(rows) == 1
    assert re.search(r"[Ii]ng.*moms", rows[0].account_name)


class TestSwedishCharacters:
  async def test_inserts_swedish_character_account_names_byte_for_byte_for_aktiebolag(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    await call_seed(session, company_id, "aktiebolag")
    accounts = await by_number(session, company_id)
    expected = {
      "1930": "Företagskonto / checkkonto",
      "1940": "Övriga bankkonton",
      "2099": "Årets resultat",
      "2440": "Leverantörsskulder",
      "2611": "Utgående moms försäljning inom Sverige, 25%",
      "2621": "Utgående moms försäljning inom Sverige, 12%",
      "2631": "Utgående moms försäljning inom Sverige, 6%",
      "2641": "Debiterad ingående moms",
      "2650": "Redovisningskonto för moms",
      "2731": "Avräkning socialavgifter",
      "2893": "Skuld till aktieägare",
      "3001": "Försäljning inom Sverige, 25 % moms",
      "3002": "Försäljning inom Sverige, 12 % moms",
      "3100": "Momsfri försäljning",
      "3900": "Övriga rörelseintäkter",
      "4000": "Varuinköp",
      "5410": "Förbrukningsinventarier",
      "5460": "Förbrukningsmaterial",
      "6530": "Redovisningstjänster",
      "6991": "Övriga avdragsgilla kostnader",
      "7010": "Löner till kollektivanställda",
      "7210": "Löner till tjänstemän",
      "7960": "Valutakursförluster",
      "8310": "Ränteintäkter",
      "8410": "Räntekostnader",
    }
    for number, name in expected.items():
      assert number in accounts, f"account {number} should be seeded"
      assert accounts[number].account_name == name, f"account {number} name"

  async def test_inserts_swedish_character_account_names_for_enskild_firma_equity_accounts(self, session: AsyncSession) -> None:
    company_id = await company_of(session, "enskild_firma")
    await call_seed(session, company_id, "enskild_firma")
    accounts = await by_number(session, company_id)

    assert accounts["2013"].account_name == "Övriga egna uttag"
    assert accounts["2018"].account_name == "Övriga egna insättningar"
    # AB-only equity accounts must not appear for enskild_firma.
    for absent in ("2081", "2091", "2099"):
      assert absent not in accounts
    # EF equity accounts must not carry the AB-oriented INK2 SRU code 7221.
    for number in ("2010", "2013", "2018"):
      assert accounts[number].sru_code is None

  async def test_stores_diacritics_as_multi_byte_utf8_not_as_ascii_folds(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    await call_seed(session, company_id, "aktiebolag")
    rows = (
      await session.execute(
        text("""
          SELECT account_number, octet_length(account_name) AS octets, char_length(account_name) AS chars
            FROM chart_of_accounts
           WHERE company_id = :c AND account_number IN ('2099', '2440', '2611', '2731', '7010', '8410')
        """),
        {"c": company_id},
      )
    ).all()
    assert len(rows) == 6
    for row in rows:
      assert row.octets > row.chars, f"account {row.account_number}: octet_length must exceed char_length"


class TestSruCodes:
  async def test_populates_sru_code_for_every_seeded_account(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    await call_seed(session, company_id, "aktiebolag")
    missing = [f"{row.account_number} ({row.account_name})" for row in await get_accounts(session, company_id) if row.sru_code is None]
    assert missing == []

  async def test_maps_representative_accounts_to_the_sru_codes_from_bas_reference(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    await call_seed(session, company_id, "aktiebolag")
    accounts = await by_number(session, company_id)
    assert accounts["2099"].sru_code == "7302"
    assert accounts["2611"].sru_code == "7369"
    assert accounts["2731"].sru_code == "7369"
    assert accounts["1930"].sru_code == "7281"
    assert accounts["3001"].sru_code == "7410"
    assert accounts["7010"].sru_code == "7514"


class TestInvariants:
  async def test_is_idempotent_a_second_call_on_a_company_that_already_has_accounts_is_a_no_op(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    await call_seed(session, company_id, "aktiebolag")
    first_count = len(await get_accounts(session, company_id))
    await call_seed(session, company_id, "aktiebolag")
    assert len(await get_accounts(session, company_id)) == first_count

  async def test_seeds_plan_type_k1_and_is_system_account_true_on_every_starter_account(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    await call_seed(session, company_id, "aktiebolag")
    row = (
      await session.execute(
        text("""
          SELECT count(*) FILTER (WHERE plan_type IS DISTINCT FROM 'k1')::int AS bad_plan,
                 count(*) FILTER (WHERE is_system_account IS DISTINCT FROM true)::int AS bad_flag
            FROM chart_of_accounts WHERE company_id = :c
        """),
        {"c": company_id},
      )
    ).one()
    assert (row.bad_plan, row.bad_flag) == (0, 0)


class TestIdeellForeningSeed:
  async def test_seeds_the_2060_series_equity_block_and_2890_and_no_owner_or_ab_accounts(self, session: AsyncSession) -> None:
    company_id = await company_of(session, "ideell_forening")
    await call_seed(session, company_id, "ideell_forening")
    accounts = await by_number(session, company_id)
    for expected in ("2067", "2068", "2069", "2890", "1930", "2440", "3100", "6991"):
      assert expected in accounts
    for absent in ("2010", "2013", "2018", "2081", "2091", "2099", "2893", "7010", "7210", "7510"):
      assert absent not in accounts
    assert [tuple(accounts[n]) for n in ("2069", "2890")] == [
      ("2069", "Årets resultat", None),
      ("2890", "Övriga kortfristiga skulder", None),
    ]

  async def test_leaves_the_aktiebolag_seed_unchanged(self, session: AsyncSession) -> None:
    company_id = await company_of(session, "aktiebolag")
    await call_seed(session, company_id, "aktiebolag")
    accounts = await by_number(session, company_id)
    for expected in ("2081", "2091", "2099", "2893", "7010", "7210", "7510"):
      assert expected in accounts
    for absent in ("2067", "2068", "2069", "2890"):
      assert absent not in accounts


class TestEkonomiskForeningSeed:
  async def test_seeds_member_capital_ink2_result_equity_and_ordinary_member_settlement(self, session: AsyncSession) -> None:
    company_id = await company_of(session, "ekonomisk_forening")
    await call_seed(session, company_id, "ekonomisk_forening")
    accounts = await by_number(session, company_id)
    for expected in ("2083", "2084", "2086", "2091", "2099", "2890", "3901", "7010", "7210", "7510"):
      assert expected in accounts
    for absent in ("2010", "2013", "2018", "2067", "2068", "2069", "2081", "2893"):
      assert absent not in accounts
    assert tuple(accounts["2083"]) == ("2083", "Medlemsinsatser", "7301")
    assert tuple(accounts["2084"]) == ("2084", "Förlagsinsatser", "7301")
    assert tuple(accounts["2086"]) == ("2086", "Reservfond", "7301")
    assert accounts["2099"].sru_code == "7302"
    assert accounts["2890"].sru_code == "7369"
    assert tuple(accounts["3901"]) == ("3901", "Medlemsavgifter", "7413")

  @pytest.mark.parametrize(
    ("entity_type", "present", "absent"),
    [
      ("enskild_firma", ("2010", "2013", "2018"), ("2081", "2083", "2890", "2893")),
      ("aktiebolag", ("2081", "2091", "2099", "2893"), ("2013", "2083", "2890", "3901")),
      ("ideell_forening", ("2067", "2068", "2069", "2890"), ("2081", "2083", "2099", "2893")),
    ],
  )
  async def test_does_not_change_the_seed(self, session: AsyncSession, entity_type: str, present: tuple[str, ...], absent: tuple[str, ...]) -> None:
    company_id = await company_of(session, entity_type)
    await call_seed(session, company_id, entity_type)
    numbers = set(await by_number(session, company_id))
    for account in present:
      assert account in numbers
    for account in absent:
      assert account not in numbers


class TestWholeSeed:
  """Fortknox addition: the per-form totals and row attributes the SQL VALUES lists inserted."""

  @pytest.mark.parametrize(
    ("entity_type", "total"),
    [("aktiebolag", 41), ("enskild_firma", 37), ("ideell_forening", 39), ("ekonomisk_forening", 44), ("bostadsrattsforening", 43), ("handelsbolag", 34)],
  )
  async def test_seeds_the_whole_starter_chart_for_the_form(self, session: AsyncSession, entity_type: str, total: int) -> None:
    company_id = await company_of(session, "aktiebolag" if entity_type == "handelsbolag" else entity_type)
    await call_seed(session, company_id, entity_type)
    assert len(await get_accounts(session, company_id)) == total

  async def test_stamps_the_company_creator_and_lets_the_trigger_set_the_revenue_vat_rates(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    await call_seed(session, company_id, "aktiebolag")
    rows = (
      await session.execute(
        text("""
          SELECT account_number, user_id, account_class, account_group, account_type, normal_balance, default_vat_rate
            FROM chart_of_accounts WHERE company_id = :c AND account_number IN ('1510', '2440', '3001', '3002', '8310')
           ORDER BY account_number
        """),
        {"c": company_id},
      )
    ).all()
    assert {row.user_id for row in rows} == {user_id}
    assert [(r.account_number, r.account_class, r.account_group, r.account_type, r.normal_balance) for r in rows] == [
      ("1510", 1, "15", "asset", "debit"),
      ("2440", 2, "24", "liability", "credit"),
      ("3001", 3, "30", "revenue", "credit"),
      ("3002", 3, "30", "revenue", "credit"),
      ("8310", 8, "83", "revenue", "credit"),
    ]
    rates = {r.account_number: r.default_vat_rate for r in rows}
    assert (float(rates["3001"]), float(rates["3002"]), rates["1510"]) == (0.25, 0.12, None)
