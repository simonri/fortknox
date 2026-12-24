"""Port of tests/pg/vat-declaration-totals-rpc.pg.test.ts: get_vat_declaration_totals, which backs the momsdeklaration and
the settlement proposal: per-account totals, settlement-shaped entries and per-source_type entry counts in one answer.

- tagged vat_settlement entries never reach the totals;
- an untagged entry touching BOTH a declaration account and 2650/1650 is "shaped": excluded from the totals and listed in
  settlement_shaped_entries;
- an opening balance dated on the period's first day never reaches the totals: it carries earlier periods, not the
  period's VAT (crm#1333, tests/pg/vat-totals-carried-entries.pg.test.ts, which also covers one dated inside the period);
- a plain 2650 payment (no declaration account) is NOT shaped;
- source_type_counts covers all posted/reversed entries in the period, tagged settlements included.

Accounted's own SQL runs beside the port as pg_temp twins (accounted_vat_totals.sql, generated verbatim by
docs/port/tools/parity/extract_vat_totals_sql.py): every answer the suite reads is compared with it, with the company's
ledger summaries built (a new company starts built) and not built. The two helpers other modules own, tax's
skattekonto_shape_accounts and invoicing's vat_invoice_deferral_shares, answer from the same twins while they are stubs
(fake_if_stubbed).
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices import service as invoices_service
from api.tax import service as tax_service
from api.tests.fixtures.kontantmetod_carry import carry_customer_invoice, insert_customer_invoice, seed_cash_company, storno_entry
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_company,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_lines,
  insert_posted_bank_journal_entry,
  insert_posted_journal_entry,
  insert_transaction,
  insert_user,
  seed_company,
)
from api.tests.parties.owner_fakes import fake_if_stubbed
from api.vat.service import get_vat_declaration_totals
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# A representative slice of ACCOUNT_RUTA, as the TS call site passes it: the list is a parameter, never baked in.
RUTA_ACCOUNTS = ["2611", "2618", "2621", "2641", "2645", "2648", "3001"]
NET_ACCOUNTS = ["2650", "1650"]
ALL_ACCOUNTS = [*RUTA_ACCOUNTS, *NET_ACCOUNTS]
# Keeps intentionally narrow VAT fixtures balanced without entering the account set the suite asserts.
BALANCING = "2999"
START, END = date(2026, 1, 1), date(2026, 12, 31)

type Row = tuple[str, int, int]


TWINS = (Path(__file__).parent / "accounted_vat_totals.sql").read_text()


async def skattekonto_shape_accounts(session: AsyncSession, company_id: UUID) -> list[str]:
  return (await session.execute(text("SELECT pg_temp.skattekonto_shape_accounts(:c)"), {"c": company_id})).scalar_one()


async def vat_invoice_deferral_shares(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM pg_temp.vat_invoice_deferral_shares(:c)"), {"c": company_id})
  return [dict(row) for row in rows.mappings()]


@pytest_asyncio.fixture(autouse=True)
async def accounted_sql(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  connection = await session.connection()
  for statement in TWINS.split("-- @@statement"):
    await connection.exec_driver_sql(statement)
  fake_if_stubbed(monkeypatch, tax_service, "skattekonto_shape_accounts", skattekonto_shape_accounts)
  fake_if_stubbed(monkeypatch, invoices_service, "vat_invoice_deferral_shares", vat_invoice_deferral_shares)


async def accounted_totals(session: AsyncSession, company_id: UUID, start: date, end: date) -> dict[str, Any]:
  result = await session.execute(
    text("SELECT pg_temp.get_vat_declaration_totals(:c, :start, :end, CAST(:all AS text[]), CAST(:ruta AS text[]), CAST(:net AS text[]))"),
    {"c": company_id, "start": start, "end": end, "all": ALL_ACCOUNTS, "ruta": RUTA_ACCOUNTS, "net": NET_ACCOUNTS},
  )
  payload: dict[str, Any] = result.scalar_one()
  payload["totals"] = [{**t, "debit": Decimal(str(t["debit"])), "credit": Decimal(str(t["credit"]))} for t in payload["totals"]]
  return payload


async def totals_of(session: AsyncSession, company_id: UUID, start: date = START, end: date = END) -> dict[str, Any]:
  """The port's answer, equal to Accounted's SQL on both paths: the ledger summaries, and the journal lines."""
  ready = text("SELECT EXISTS (SELECT 1 FROM ledger_account_days_companies WHERE company_id = :c)")
  assert (await session.execute(ready, {"c": company_id})).scalar_one()
  answers = []
  for built in (True, False):
    if not built:
      await session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": company_id})
    answers.append(await get_vat_declaration_totals(session, company_id, start, end, ALL_ACCOUNTS, RUTA_ACCOUNTS, NET_ACCOUNTS))
    assert answers[-1] == await accounted_totals(session, company_id, start, end)
  await session.execute(text("INSERT INTO ledger_account_days_companies (company_id) VALUES (:c)"), {"c": company_id})
  assert answers[0] == answers[1]
  return answers[0]


def by_account(payload: dict[str, Any]) -> dict[str, tuple[Decimal, Decimal]]:
  return {t["account_number"]: (t["debit"], t["credit"]) for t in payload["totals"]}


async def entry(
  session: AsyncSession,
  seeded: Seeded,
  number: int,
  rows: list[Row],
  *,
  source_type: str = "manual",
  source_id: UUID | None = None,
  on: date = date(2026, 3, 15),
  description: str = "VAT RPC test",
  fiscal_period_id: UUID | None = None,
) -> UUID:
  lines = [Line(account, debit, credit) for account, debit, credit in rows]
  if source_type == "bank_transaction":
    amount = sum((Decimal(debit) - Decimal(credit) for account, debit, credit in rows if account == "1930"), Decimal(0))
    transaction_id = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=amount, transaction_date=on)
    return await insert_posted_bank_journal_entry(
      session, seeded, transaction_id=transaction_id, voucher_number=number, lines=lines, entry_date=on, description=description
    )
  return await insert_posted_journal_entry(
    session,
    seeded,
    voucher_number=number,
    lines=lines,
    entry_date=on,
    description=description,
    source_type=source_type,
    source_id=source_id,
    fiscal_period_id=fiscal_period_id,
  )


async def mark_cutoff_entry(session: AsyncSession, seeded: Seeded, kind: str, journal_entry_id: UUID) -> None:
  """Record a verifikat as one of the four kontantmetod cut-off postings, as postKontantmetodCutoff does after posting."""
  await session.execute(
    text("INSERT INTO kontantmetod_cutoff_entries (company_id, fiscal_period_id, kind, journal_entry_id) VALUES (:c, :fp, :k, :je)"),
    {"c": seeded.company_id, "fp": seeded.fiscal_period_id, "k": kind, "je": journal_entry_id},
  )


class TestGetVatDeclarationTotals:
  async def test_aggregates_per_account_debit_and_credit_sums_for_posted_entries(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await entry(session, s, 1, [("3001", 0, 10000), ("2611", 0, 2500), ("1930", 12500, 0)], source_type="invoice_created")
    await entry(session, s, 2, [("2641", 250, 0), ("1930", 0, 1250), ("6110", 1000, 0)], source_type="bank_transaction")

    payload = await totals_of(session, s.company_id)
    # Non-VAT accounts (1930, 6110) never appear: they are outside the accounts asked for.
    assert by_account(payload) == {"2611": (0, 2500), "2641": (250, 0), "3001": (0, 10000)}
    assert payload["settlement_shaped_entries"] == []
    assert payload["source_type_counts"] == {"invoice_created": 1, "bank_transaction": 1}

  async def test_excludes_draft_entries_and_entries_outside_the_period(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    previous_year = await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
    draft = await insert_draft_journal_entry(session, s, voucher_number=1, entry_date=date(2026, 3, 15))
    await insert_lines(session, draft, [Line("2611", credit_amount=999)])
    await entry(session, s, 2, [("2611", 0, 777), (BALANCING, 777, 0)], on=date(2025, 12, 31), fiscal_period_id=previous_year)
    await entry(session, s, 3, [("2611", 0, 100), (BALANCING, 100, 0)], on=date(2026, 6, 30))

    payload = await totals_of(session, s.company_id)
    assert by_account(payload)["2611"] == (0, 100)
    assert payload["source_type_counts"] == {"manual": 1}

  async def test_excludes_tagged_vat_settlement_entries_from_totals_without_shaping_them(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await entry(session, s, 1, [("2611", 0, 2500), (BALANCING, 2500, 0)], source_type="invoice_created")
    # The app's own settlement flow: tagged, filtered by source_type alone.
    await entry(session, s, 2, [("2611", 2500, 0), ("2650", 0, 2500)], source_type="vat_settlement")

    payload = await totals_of(session, s.company_id)
    assert by_account(payload)["2611"] == (0, 2500)
    assert payload["settlement_shaped_entries"] == []
    # The metadata scan always counted tagged settlements: preserved.
    assert payload["source_type_counts"] == {"invoice_created": 1, "vat_settlement": 1}

  async def test_shapes_an_untagged_manual_momsomforing(self, session: AsyncSession) -> None:
    """Excluded from the totals and surfaced for gating (#984)."""
    s = await seed_company(session)
    await entry(session, s, 1, [("2611", 0, 2500), ("2641", 1000, 0), ("3001", 0, 10000), (BALANCING, 11500, 0)], source_type="invoice_created")
    # Manual settlement clearing the period to 2650, booked without the vat_settlement source_type (before #980 shipped).
    shaped = await entry(session, s, 2, [("2611", 2500, 0), ("2641", 0, 1000), ("2650", 0, 1500)], on=date(2026, 3, 31))

    payload = await totals_of(session, s.company_id)
    # Without the shape exclusion every ruta reads 0 after the settlement. Its 2650 line is excluded with the rest of it.
    assert by_account(payload) == {"2611": (0, 2500), "2641": (1000, 0), "3001": (0, 10000)}
    assert payload["settlement_shaped_entries"] == [
      {"id": str(shaped), "status": "posted", "entry_date": "2026-03-31", "source_type": "manual", "voucher_series": "A", "voucher_number": 2}
    ]

  async def test_shapes_a_storno_of_a_settlement_so_annullera_never_reinflates_the_rutor(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await entry(session, s, 1, [("2611", 0, 100), (BALANCING, 100, 0)], source_type="invoice_created")
    # The tagged settlement itself is filtered by source_type; its storno is untagged and would otherwise re-credit 2611.
    await entry(session, s, 2, [("2611", 0, 100), ("2650", 100, 0)], source_type="storno")

    payload = await totals_of(session, s.company_id)
    assert by_account(payload)["2611"] == (0, 100)
    assert [e["source_type"] for e in payload["settlement_shaped_entries"]] == ["storno"]

  async def test_leaves_an_opening_balance_on_the_periods_first_day_out(self, session: AsyncSession) -> None:
    """crm#1333: input VAT and a VAT debt carried in through the opening balance of a migrating company belong to the
    declaration of the period they arose in, and the IB is no momsredovisning either."""
    s = await seed_company(session)
    await entry(session, s, 1, [("2641", 500, 0), ("2650", 0, 300), ("1930", 0, 200)], source_type="opening_balance", on=START)

    payload = await totals_of(session, s.company_id)
    assert by_account(payload) == {}
    assert payload["settlement_shaped_entries"] == []
    # Still a verifikat of the period.
    assert payload["source_type_counts"] == {"opening_balance": 1}

  async def test_does_not_shape_a_plain_vat_payment_on_2650(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await entry(session, s, 1, [("2611", 0, 100), (BALANCING, 100, 0)], source_type="invoice_created")
    # Paying last period's VAT debt: 2650 against the bank account, no declaration account touched.
    await entry(session, s, 2, [("2650", 75, 0), ("1930", 0, 75)], source_type="bank_transaction")

    payload = await totals_of(session, s.company_id)
    assert by_account(payload) == {"2611": (0, 100), "2650": (75, 0)}
    assert payload["settlement_shaped_entries"] == []

  async def test_includes_the_cash_method_cut_off_but_excludes_the_vandning_its_marker_names(self, session: AsyncSession) -> None:
    """Both verifikat carry descriptions no filter would ever match: the exclusion follows
    kontantmetod_cutoff_entries.kind, so 2618 keeps the cut-off's 250 and loses the vändning's."""
    s = await seed_company(session)
    year_end: dict[str, Any] = {"source_type": "year_end", "source_id": s.fiscal_period_id}
    cutoff = await entry(session, s, 1, [("2618", 0, 250), (BALANCING, 250, 0)], description="Omformulerad avgränsning 2026", **year_end)
    reversal = await entry(session, s, 2, [("2618", 250, 0), (BALANCING, 0, 250)], description="Omformulerad vändning 2027", **year_end)
    await mark_cutoff_entry(session, s, "receivable", cutoff)
    await mark_cutoff_entry(session, s, "receivable_reversal", reversal)

    payload = await totals_of(session, s.company_id)
    assert by_account(payload)["2618"] == (0, 250)
    assert payload["source_type_counts"] == {"year_end": 2}

  async def test_counts_an_unmarked_year_end_entry_even_with_the_old_cut_off_wording(self, session: AsyncSession) -> None:
    """Only a recorded marker takes a verifikat out of a filed figure, never its Swedish text."""
    s = await seed_company(session)
    await entry(
      session,
      s,
      1,
      [("2618", 250, 0), (BALANCING, 0, 250)],
      source_type="year_end",
      source_id=s.fiscal_period_id,
      description="Vändning kundfordringar bokslut (kontantmetoden)",
    )
    assert by_account(await totals_of(session, s.company_id))["2618"] == (250, 0)

  async def test_counts_a_per_invoice_kontantmetod_carry_and_its_storno_nets_it_out(self, session: AsyncSession) -> None:
    """Årsomföring (20261018131100, #3440): the carry is the invoice's booking in the final period of the closed year, so
    its moms IS the figure. A storno on the carry's own date takes it back out of the same period."""
    company = await seed_cash_company(session)
    kept = await insert_customer_invoice(session, company)
    await carry_customer_invoice(session, company, kept)
    totals = by_account(await totals_of(session, company.company_id))
    assert totals["3001"] == (0, 1000)
    assert totals["2611"] == (0, 250)

    undone = await insert_customer_invoice(session, company)
    carry = await carry_customer_invoice(session, company, undone)
    await storno_entry(session, company, carry)
    assert by_account(await totals_of(session, company.company_id))["2611"] == (250, 500)

  async def test_scopes_everything_to_the_requested_company(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    await entry(session, a, 1, [("2611", 0, 100), (BALANCING, 100, 0)])
    await entry(session, b, 1, [("2611", 0, 999), (BALANCING, 999, 0)])

    payload = await totals_of(session, a.company_id)
    assert by_account(payload)["2611"] == (0, 100)
    assert payload["source_type_counts"] == {"manual": 1}

  async def test_returns_empty_sections_for_a_company_without_entries(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await totals_of(session, s.company_id) == {
      "totals": [],
      "settlement_shaped_entries": [],
      "source_type_counts": {},
      "counted_opening_balances": [],
    }


class TestAgreesWithAccountedsSql:
  """What the original suite leaves to other files, compared with Accounted's SQL by totals_of."""

  @pytest.mark.parametrize("entity_type", ["aktiebolag", "enskild_firma"])
  async def test_the_shapes_and_their_near_misses(self, session: AsyncSession, entity_type: str) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id, entity_type=entity_type)
    s = Seeded(user_id, company_id, await insert_fiscal_period(session, user_id, company_id))
    verifikat: list[list[Row]] = [
      [("2611", 300, 0), ("1630", 0, 300)],
      [("2611", 300, 0), ("2012", 0, 300)],
      [("5410", 400, 0), ("2641", 100, 0), ("1630", 0, 500)],
      [("1930", 1350, 0), ("3001", 0, 1000), ("2611", 0, 250), ("2650", 0, 100)],
      [("2641", 0, 488), ("2650", 0, 891), ("6992", 1379, 0)],
      [("1510", 1000, 0), ("3001", 0, 1000), ("2611", 250, 0), ("2650", 0, 250)],
      [("1650", 150, 0), ("1630", 0, 150)],
    ]
    ids = [str(await entry(session, s, number, rows)) for number, rows in enumerate(verifikat, start=1)]
    shaped = {e["id"] for e in (await totals_of(session, company_id))["settlement_shaped_entries"]}
    expected = {0, 4, 5} | ({1} if entity_type == "enskild_firma" else set())
    assert shaped == {ids[i] for i in expected}

  async def test_a_mark_takes_the_verifikat_and_its_storno_out_of_the_shapes(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    marked = await entry(session, s, 1, [("2611", 100, 0), ("2650", 0, 100)])
    storno = await insert_posted_journal_entry(
      session,
      s,
      voucher_number=2,
      entry_date=date(2026, 3, 16),
      source_type="storno",
      reverses_id=marked,
      lines=[Line("2611", credit_amount=100), Line("2650", debit_amount=100)],
    )
    mark = text("INSERT INTO vat_momsredovisning_marks (company_id, journal_entry_id, action, actor, created_at) VALUES (:c, :je, :a, :u, :at)")
    before = (await totals_of(session, s.company_id))["settlement_shaped_entries"]
    assert [e["id"] for e in before] == [str(marked), str(storno)]
    await session.execute(mark, {"c": s.company_id, "je": marked, "a": "not_momsredovisning", "u": s.user_id, "at": datetime(2026, 4, 1, tzinfo=UTC)})
    payload = await totals_of(session, s.company_id)
    assert payload["settlement_shaped_entries"] == []
    assert by_account(payload)["2611"] == (100, 100)
    await session.execute(mark, {"c": s.company_id, "je": marked, "a": "withdrawn", "u": s.user_id, "at": datetime(2026, 4, 2, tzinfo=UTC)})
    assert (await totals_of(session, s.company_id))["settlement_shaped_entries"] == before

  async def test_an_opening_balance_inside_the_period_counts_only_when_nothing_precedes_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    ib = await entry(session, s, 1, [("2641", 500, 0), ("2650", 0, 500)], source_type="opening_balance", on=date(2026, 5, 1))
    payload = await totals_of(session, s.company_id)
    assert payload["counted_opening_balances"] == [{"id": str(ib), "status": "posted", "entry_date": "2026-05-01"}]
    assert by_account(payload) == {"2641": (500, 0), "2650": (0, 500)}

    await entry(session, s, 2, [("2611", 0, 100), (BALANCING, 100, 0)], on=date(2026, 3, 1))
    payload = await totals_of(session, s.company_id)
    assert payload["counted_opening_balances"] == []
    assert by_account(payload) == {"2611": (0, 100)}

  async def test_leaves_the_posted_bokslut_out(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await entry(session, s, 1, [("3001", 0, 1000), (BALANCING, 1000, 0)])
    closing = await entry(session, s, 2, [("3001", 1000, 0), (BALANCING, 0, 1000)], source_type="year_end", on=END)
    await session.execute(text("UPDATE fiscal_periods SET closing_entry_id = :je WHERE id = :fp"), {"je": closing, "fp": s.fiscal_period_id})
    payload = await totals_of(session, s.company_id)
    assert by_account(payload) == {"3001": (0, 1000)}
    assert payload["source_type_counts"] == {"manual": 1}

  async def test_reads_a_sale_an_invoice_deferred_with_moms_as_the_sale(self, session: AsyncSession) -> None:
    """crm#1919: the 2990 line counts on 3001 at the part of the class its periodisering with moms holds (300 of 900)."""
    company = await seed_cash_company(session, "accrual")
    invoice = await insert_customer_invoice(session, company, subtotal=900, vat=75)
    item = uuid4()
    await session.execute(
      text("""
        INSERT INTO invoice_items (id, invoice_id, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount)
        VALUES (:id, :invoice, 'Support', 1, 'st', 300, 300, 25, 75)
      """),
      {"id": item, "invoice": invoice},
    )
    origin = await entry(
      session,
      company.seeded,
      1,
      [("1510", 975, 0), ("2990", 0, 900), ("2611", 0, 75)],
      source_type="invoice_created",
      source_id=invoice,
    )
    await session.execute(
      text("""
        INSERT INTO accrual_schedules
          (user_id, company_id, direction, invoice_id, invoice_item_id, balance_account, target_account, total_amount,
           period_start, period_end, months, origin_journal_entry_id)
        VALUES (:u, :c, 'revenue', :invoice, :item, '2990', '3001', 300, '2026-04-01', '2026-06-30', 3, :origin)
      """),
      {"u": company.user_id, "c": company.company_id, "invoice": invoice, "item": item, "origin": origin},
    )
    assert by_account(await totals_of(session, company.company_id)) == {"2611": (0, 75), "3001": (0, 300)}

  async def test_a_signed_in_user_reads_only_a_company_of_theirs(self, session: AsyncSession) -> None:
    """The SQL was SECURITY INVOKER: under RLS an outsider got an empty answer."""
    s = await seed_company(session)
    outsider = await seed_company(session)
    await entry(session, s, 1, [("2611", 0, 100), (BALANCING, 100, 0)])
    arguments = (START, END, ALL_ACCOUNTS, RUTA_ACCOUNTS, NET_ACCOUNTS)
    async with as_user(session, s.user_id, s.company_id):
      own = await get_vat_declaration_totals(session, s.company_id, *arguments)
    async with as_user(session, outsider.user_id, outsider.company_id):
      foreign = await get_vat_declaration_totals(session, s.company_id, *arguments)
    assert by_account(own) == {"2611": (0, 100)}
    assert (foreign["totals"], foreign["source_type_counts"]) == ([], {})
