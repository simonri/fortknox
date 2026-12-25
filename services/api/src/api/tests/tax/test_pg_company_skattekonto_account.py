"""Port of tests/pg/company-skattekonto-account.pg.test.ts: the skattekonto's ledger account per company (migration
20261015030000, PH 175): 1630, or 2012 for an enskild firma that runs it in eget kapital.

- company_skattekonto_account: 2012 only for an enskild firma whose setting says 2012; every other form and every unset
  value is 1630, and the legal form falls back to companies.entity_type like the app does;
- the CHECK accepts only 1630, 2012 or NULL;
- derive_skattekonto_account: what the books say (1630 wins, then 2012, else None), drafts never count;
- skattekonto_shape_accounts and the VAT functions: a pure 26xx/2012 verifikat is a settlement against the skattekonto
  in an enskild firma (excluded from the rutor, listed as settlement-shaped) and an ordinary verifikat in an aktiebolag;
- a stranger reads 1630, never the company's setting.

While invoicing's vat_invoice_deferral_shares is a stub, Accounted's own SQL answers for it (accounted_sql).

Dropped: 'the one-time backfill' (a data migration over existing companies; Fortknox starts fresh, PLAN 1 Data) and the
EXECUTE grants, the second half of 'a member reads the setting' (no client database roles, PLAN 4.1 step 4).
"""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.reports.service import VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS
from api.tax.skattekonto_account import company_skattekonto_account, derive_skattekonto_account, skattekonto_shape_accounts
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_lines,
  insert_posted_journal_entry,
  insert_user,
  refused,
)
from api.tests.vat.conftest import accounted_sql
from api.vat.service import get_vat_declaration_totals, get_vat_ruta_source_lines
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["accounted_sql"]

ALL_ACCOUNTS = [*VAT_ACCOUNTS, *VAT_SETTLEMENT_NET_ACCOUNTS]
START, END = date(2026, 1, 1), date(2026, 12, 31)
NO_COMPANY = UUID(int=0)

type Row = tuple[str, int, int]


class Books:
  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session = session
    self.seeded = seeded
    self.company_id = seeded.company_id
    self._voucher_number = 0

  async def post(self, rows: Sequence[Row], source_type: str = "manual") -> UUID:
    self._voucher_number += 1
    return await insert_posted_journal_entry(
      self.session,
      self.seeded,
      voucher_number=self._voucher_number,
      entry_date=date(2026, 3, 15),
      source_type=source_type,
      lines=[Line(account, debit, credit) for account, debit, credit in rows],
    )

  async def figure(self) -> dict[str, Any]:
    return await get_vat_declaration_totals(self.session, self.company_id, START, END, ALL_ACCOUNTS, VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS)

  async def drill_down_ids(self) -> list[UUID]:
    lines = await get_vat_ruta_source_lines(self.session, self.company_id, START, END, ALL_ACCOUNTS, VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS)
    return [line["journal_entry_id"] for line in lines]


async def seed(
  session: AsyncSession, entity_type: str, stored: str | None = None, *, settings_entity_type: str | None = "same", with_settings: bool = True
) -> Books:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type=entity_type)
  await insert_company_member(session, company_id, user_id, "owner")
  if with_settings:
    await session.execute(
      text("INSERT INTO company_settings (user_id, company_id, entity_type, skattekonto_account) VALUES (:u, :c, :form, :stored)"),
      {"u": user_id, "c": company_id, "form": entity_type if settings_entity_type == "same" else settings_entity_type, "stored": stored},
    )
  return Books(session, Seeded(user_id, company_id, await insert_fiscal_period(session, user_id, company_id)))


def amount_on(payload: dict[str, Any], account: str, side: str) -> Decimal:
  return next((Decimal(t[side]) for t in payload["totals"] if t["account_number"] == account), Decimal(0))


class TestCompanySkattekontoAccount:
  async def test_is_2012_only_for_an_enskild_firma_that_chose_it(self, session: AsyncSession) -> None:
    for stored, expected in (("2012", "2012"), ("1630", "1630"), (None, "1630")):
      assert await company_skattekonto_account(session, (await seed(session, "enskild_firma", stored)).company_id) == expected

  async def test_is_always_1630_for_an_aktiebolag_whatever_is_stored(self, session: AsyncSession) -> None:
    for stored in ("2012", None):
      assert await company_skattekonto_account(session, (await seed(session, "aktiebolag", stored)).company_id) == "1630"

  async def test_falls_back_to_the_companys_entity_type_and_to_1630_without_settings_or_company(self, session: AsyncSession) -> None:
    fallback = await seed(session, "enskild_firma", "2012", settings_entity_type=None)
    assert await company_skattekonto_account(session, fallback.company_id) == "2012"
    no_settings = await seed(session, "enskild_firma", with_settings=False)
    assert await company_skattekonto_account(session, no_settings.company_id) == "1630"
    assert await company_skattekonto_account(session, NO_COMPANY) == "1630"

  async def test_refuses_any_other_account(self, session: AsyncSession) -> None:
    books = await seed(session, "enskild_firma")
    async with refused(session, "company_settings_skattekonto_account_check"):
      await session.execute(text("UPDATE company_settings SET skattekonto_account = '1930' WHERE company_id = :c"), {"c": books.company_id})

  async def test_a_member_reads_the_setting_a_stranger_reads_1630(self, session: AsyncSession) -> None:
    owner = await seed(session, "enskild_firma", "2012")
    await owner.post([("2012", 3000, 0), ("1930", 0, 3000)])
    stranger = await seed(session, "enskild_firma")
    async with as_user(session, owner.seeded.user_id):
      assert await company_skattekonto_account(session, owner.company_id) == "2012"
      assert await derive_skattekonto_account(session, owner.company_id) == "2012"
      assert await skattekonto_shape_accounts(session, owner.company_id) == ["1630", "2012"]
    async with as_user(session, stranger.seeded.user_id):
      assert await company_skattekonto_account(session, owner.company_id) == "1630"
      assert await derive_skattekonto_account(session, owner.company_id) is None
      assert await skattekonto_shape_accounts(session, owner.company_id) == ["1630"]


class TestDeriveSkattekontoAccount:
  async def test_reads_the_books_nothing_2012_only_then_1630_wins(self, session: AsyncSession) -> None:
    books = await seed(session, "enskild_firma")
    assert await derive_skattekonto_account(session, books.company_id) is None

    # A draft on 1630 is no evidence.
    draft_id = await insert_draft_journal_entry(session, books.seeded)
    await insert_lines(session, draft_id, (Line("1630", 100, 0), Line("1930", 0, 100)))
    assert await derive_skattekonto_account(session, books.company_id) is None
    await books.post([("2012", 3000, 0), ("1930", 0, 3000)])
    assert await derive_skattekonto_account(session, books.company_id) == "2012"

    await books.post([("1630", 500, 0), ("1930", 0, 500)])
    assert await derive_skattekonto_account(session, books.company_id) == "1630"


SALE: list[Row] = [("1510", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)]


@pytest.mark.usefixtures("accounted_sql")
class TestVatFunctionsAPure26xxMovementAgainst2012:
  async def test_names_1630_and_2012_as_the_skattekonto_of_an_enskild_firma_1630_of_an_aktiebolag(self, session: AsyncSession) -> None:
    assert await skattekonto_shape_accounts(session, (await seed(session, "enskild_firma")).company_id) == ["1630", "2012"]
    assert await skattekonto_shape_accounts(session, (await seed(session, "enskild_firma", "2012")).company_id) == ["1630", "2012"]
    assert await skattekonto_shape_accounts(session, (await seed(session, "aktiebolag", "2012")).company_id) == ["1630"]

  async def test_excludes_2611_d_2012_k_in_an_enskild_firma_whichever_account_it_runs_today(self, session: AsyncSession) -> None:
    for stored in ("2012", None):
      books = await seed(session, "enskild_firma", stored)
      await books.post(SALE, "invoice_created")
      settled_id = await books.post([("2611", 250, 0), ("2012", 0, 250)], "import")

      payload = await books.figure()
      # Only the sale is left on ruta 10's account.
      assert amount_on(payload, "2611", "credit") == 250
      assert amount_on(payload, "2611", "debit") == 0
      assert [e["id"] for e in payload["settlement_shaped_entries"]] == [str(settled_id)]
      assert settled_id not in await books.drill_down_ids()

  async def test_keeps_counting_the_same_verifikat_in_an_aktiebolag_2012_is_no_skattekonto_there(self, session: AsyncSession) -> None:
    books = await seed(session, "aktiebolag", "2012")
    await books.post(SALE, "invoice_created")
    entry_id = await books.post([("2611", 250, 0), ("2012", 0, 250)], "import")

    assert (await books.figure())["settlement_shaped_entries"] == []
    assert entry_id in await books.drill_down_ids()

  async def test_still_treats_a_business_verifikat_against_2012_as_business(self, session: AsyncSession) -> None:
    books = await seed(session, "enskild_firma", "2012")
    business_id = await books.post([("5410", 400, 0), ("2641", 100, 0), ("2012", 0, 500)])

    payload = await books.figure()
    assert payload["settlement_shaped_entries"] == []
    assert amount_on(payload, "2641", "debit") == 100
    assert business_id in await books.drill_down_ids()
