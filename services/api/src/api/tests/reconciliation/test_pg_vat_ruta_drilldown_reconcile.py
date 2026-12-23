"""Port of tests/pg/vat-ruta-drilldown-reconcile.pg.test.ts: the VAT ruta drill-down returns exactly the lines the filed
figure sums.

get_vat_declaration_totals drops four classes of entry before summing: posted closing entries, source_type
'vat_settlement', the marked kontantmetod reversals, and any entry shaped like a momsredovisning (a ruta line with
2650/1650, or a pure 26xx movement against the skattekonto 1630), and since crm#1333 an opening balance dated on the
period's first day, with its stornos and rättelser. get_vat_ruta_source_lines must drop the same ones. A
momsdeklaration is räkenskapsinformation (BFL 5 kap.) and the drill-down substantiates the filed figure, so the headline
case is one equality per account: the drill-down's sum equals the figure's total.

Both functions are vat's (python_service, wave 4) and stubs here, as is the cut-off link the carries take, so the six ledger cases are needs_stub (PLAN 4.10)
with their full scenario. The last case asserted EXECUTE grants (anon refused, authenticated and service_role allowed)
and one SQL overload: the grants have no counterpart under PLAN 4.1 step 4 (no roles), and the one-signature half is
that no SQL get_vat_ruta_source_lines is left beside the Python service (PLAN 4.1 step 5).
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.tests.fixtures.kontantmetod_carry import CashCompany, carry_customer_invoice, insert_customer_invoice, storno_entry
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, seed_company
from api.vat.service import get_vat_declaration_totals, get_vat_ruta_source_lines
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

needs_drill_down = pytest.mark.needs_stub("api.vat.service.get_vat_ruta_source_lines")
# The seed's per-invoice carries (10.) are marked by bookkeeping's RPC.
needs_cutoff_link = pytest.mark.needs_stub("api.bookkeeping.kontantmetod_cutoff.record_kontantmetod_cutoff_link")
needs_totals = pytest.mark.needs_stub("api.vat.service.get_vat_declaration_totals")

# A representative slice of ACCOUNT_RUTA, as the TS call site passes it: the list is a parameter, never baked in.
RUTA_ACCOUNTS = ["2611", "2641", "2645", "3001"]
NET_ACCOUNTS = ["2650", "1650"]
ALL_ACCOUNTS = [*RUTA_ACCOUNTS, *NET_ACCOUNTS]
BALANCING = "2999"
START, END = date(2026, 1, 1), date(2026, 12, 31)


async def figure_totals(session: AsyncSession, company_id: UUID) -> dict[str, dict[str, Any]]:
  payload = await get_vat_declaration_totals(session, company_id, START, END, ALL_ACCOUNTS, RUTA_ACCOUNTS, NET_ACCOUNTS)
  return {t["account_number"]: t for t in payload["totals"]}


async def drill_down(session: AsyncSession, company_id: UUID, accounts: list[str]) -> list[dict[str, Any]]:
  return await get_vat_ruta_source_lines(session, company_id, START, END, accounts, RUTA_ACCOUNTS, NET_ACCOUNTS, None, None, None, None, 501)


def sum_of(lines: list[dict[str, Any]]) -> tuple[Decimal, Decimal]:
  debit = sum((Decimal(str(line.get("debit_amount") or 0)) for line in lines), Decimal(0))
  credit = sum((Decimal(str(line.get("credit_amount") or 0)) for line in lines), Decimal(0))
  return debit, credit


class Ledger:
  def __init__(self, seeded: Seeded, plain_entry_id: UUID, carry_entry_id: UUID) -> None:
    self.seeded = seeded
    self.plain_entry_id = plain_entry_id
    self.carry_entry_id = carry_entry_id


async def entry(
  session: AsyncSession,
  s: Seeded,
  number: int,
  description: str,
  lines: list[tuple[str, int, int]],
  *,
  source_type: str = "manual",
  source_id: UUID | None = None,
  on: date = date(2026, 3, 15),
) -> UUID:
  return await insert_posted_journal_entry(
    session,
    s,
    voucher_number=number,
    entry_date=on,
    description=description,
    source_type=source_type,
    source_id=source_id,
    lines=tuple(Line(account, debit, credit) for account, debit, credit in lines),
  )


async def mark_cutoff(session: AsyncSession, s: Seeded, kind: str, journal_entry_id: UUID) -> None:
  """Record a verifikat as one of the four kontantmetod cut-off postings."""
  await session.execute(
    text("INSERT INTO kontantmetod_cutoff_entries (company_id, fiscal_period_id, kind, journal_entry_id) VALUES (:c, :fp, :k, :je)"),
    {"c": s.company_id, "fp": s.fiscal_period_id, "k": kind, "je": journal_entry_id},
  )


async def seed_ledger(session: AsyncSession) -> Ledger:
  s = await seed_company(session)
  fp = s.fiscal_period_id
  # 1. A plain sale: in BOTH the figure and the drill-down.
  plain = await entry(session, s, 1, "Vanlig försäljning", [("3001", 0, 800), ("2611", 0, 200), (BALANCING, 1000, 0)])
  # 2. A tagged momsredovisning: excluded from the figure.
  await entry(session, s, 2, "Momsredovisning", [("2611", 200, 0), ("2650", 0, 200)], source_type="vat_settlement")
  # 3. The settlement SHAPE without the tag: a ruta account plus 2650.
  await entry(session, s, 3, "Otaggad momsredovisning", [("2641", 0, 125), ("2650", 125, 0)])
  # 4. A kontantmetod cut-off pair in its historical wording with marker rows. The cut-off is COUNTED (the final-period
  #    reporting bokslutsmetoden requires); only its vändning is excluded, by the marker.
  legacy_cutoff = await entry(
    session, s, 4, "Leverantörsskulder vid bokslut (kontantmetoden)", [("2641", 50, 0), (BALANCING, 0, 50)], source_type="year_end", source_id=fp
  )
  await mark_cutoff(session, s, "payable", legacy_cutoff)
  legacy_reversal = await entry(
    session, s, 41, "Vändning leverantörsskulder bokslut (kontantmetoden)", [("2641", 0, 50), (BALANCING, 50, 0)], source_type="year_end", source_id=fp
  )
  await mark_cutoff(session, s, "payable_reversal", legacy_reversal)
  # 5. Two opening balances (crm#1333). One dated inside the period (a mid-year migration) counts in the figure, so the
  #    drill-down lists it; one dated on the period's first day carries only earlier periods, so neither has it.
  await entry(session, s, 5, "Ingående balans", [("2641", 75, 0), (BALANCING, 0, 75)], source_type="opening_balance")
  await entry(session, s, 55, "Ingående balans vid årets början", [("2641", 33, 0), (BALANCING, 0, 33)], source_type="opening_balance", on=date(2026, 1, 1))
  # 6. A posted closing entry, excluded once the period points at it.
  closing = await entry(session, s, 6, "Bokslutsverifikat", [("2611", 0, 40), (BALANCING, 40, 0)], source_type="year_end")
  await session.execute(text("UPDATE fiscal_periods SET closing_entry_id = :je WHERE id = :fp"), {"je": closing, "fp": fp})
  # 7. A cut-off pair worded so no text filter would catch it: the vändning is excluded by the marker anyway.
  reworded_cutoff = await entry(session, s, 7, "Omformulerad avgränsning 2026", [("3001", 0, 20), (BALANCING, 20, 0)], source_type="year_end", source_id=fp)
  await mark_cutoff(session, s, "receivable", reworded_cutoff)
  reworded_reversal = await entry(session, s, 71, "Omformulerad vändning 2027", [("3001", 20, 0), (BALANCING, 0, 20)], source_type="year_end", source_id=fp)
  await mark_cutoff(session, s, "receivable_reversal", reworded_reversal)
  # 8. The old vändning wording with NO marker: counted in both. Text alone removes nothing.
  await entry(session, s, 8, "Vändning kundfordringar bokslut (kontantmetoden)", [("2611", 30, 0), (BALANCING, 0, 30)], source_type="year_end")
  # 9. The second settlement shape (20260920182259, #2805): output VAT straight against the skattekonto, nothing else.
  await entry(session, s, 9, "Moms direkt mot skattekontot", [("2611", 60, 0), ("1630", 0, 60)])
  # 10. A per-invoice kontantmetod carry (#3440, 20261018131100), and a second one stornoed on its own date. Nothing in a
  #     per-invoice marker is excluded: both carries and the storno count in the figure and in the drill-down alike.
  company = CashCompany(s.user_id, s.company_id, fp, fp)
  carry = await carry_customer_invoice(session, company, await insert_customer_invoice(session, company))
  stornoed = await carry_customer_invoice(session, company, await insert_customer_invoice(session, company))
  await storno_entry(session, company, stornoed)
  return Ledger(s, plain, carry)


class TestVatRutaDrillDownReconcilesWithTheDeclarationFigure:
  @needs_cutoff_link
  @needs_drill_down
  @needs_totals
  async def test_sums_identically_to_the_figure_for_every_account(self, session: AsyncSession) -> None:
    ledger = await seed_ledger(session)
    company_id = ledger.seeded.company_id
    totals = await figure_totals(session, company_id)
    mismatches = []
    for account in ALL_ACCOUNTS:
      debit, credit = sum_of(await drill_down(session, company_id, [account]))
      figure = totals.get(account, {"debit": 0, "credit": 0})
      if round(debit * 100) != round(Decimal(str(figure["debit"])) * 100) or round(credit * 100) != round(Decimal(str(figure["credit"])) * 100):
        mismatches.append(f"{account}: drill-down {debit}/{credit} vs figure {figure['debit']}/{figure['credit']}")
    assert mismatches == []

  @needs_cutoff_link
  @needs_drill_down
  async def test_still_returns_the_ordinary_sale_it_is_meant_to_explain(self, session: AsyncSession) -> None:
    ledger = await seed_ledger(session)
    lines = await drill_down(session, ledger.seeded.company_id, ["2611"])
    assert len(lines) > 0
    assert ledger.plain_entry_id in [UUID(str(line["journal_entry_id"])) for line in lines]
    # The sale's own lines: the per-invoice carries (10.) also credit 2611.
    assert sum_of([line for line in lines if UUID(str(line["journal_entry_id"])) == ledger.plain_entry_id])[1] == 200

  @needs_cutoff_link
  @needs_drill_down
  async def test_excludes_tagged_settlements_shaped_settlements_marked_reversals_and_closing_entries(self, session: AsyncSession) -> None:
    ledger = await seed_ledger(session)
    descriptions = [line["description"] for line in await drill_down(session, ledger.seeded.company_id, ALL_ACCOUNTS)]
    assert "Momsredovisning" not in descriptions
    assert "Otaggad momsredovisning" not in descriptions
    assert "Moms direkt mot skattekontot" not in descriptions
    assert "Vändning leverantörsskulder bokslut (kontantmetoden)" not in descriptions
    # Marked, but worded so no text filter would catch it.
    assert "Omformulerad vändning 2027" not in descriptions
    assert "Bokslutsverifikat" not in descriptions
    # The cut-offs themselves stay in: only the vändningar are excluded.
    assert "Leverantörsskulder vid bokslut (kontantmetoden)" in descriptions
    assert "Omformulerad avgränsning 2026" in descriptions

  @needs_cutoff_link
  @needs_drill_down
  async def test_counts_a_per_invoice_carry_which_no_marker_kind_excludes(self, session: AsyncSession) -> None:
    ledger = await seed_ledger(session)
    lines = await drill_down(session, ledger.seeded.company_id, ["2611"])
    assert ledger.carry_entry_id in [UUID(str(line["journal_entry_id"])) for line in lines]

  @needs_cutoff_link
  @needs_drill_down
  async def test_keeps_an_unmarked_entry_that_merely_carries_the_old_vandning_wording(self, session: AsyncSession) -> None:
    ledger = await seed_ledger(session)
    descriptions = [line["description"] for line in await drill_down(session, ledger.seeded.company_id, ["2611"])]
    assert "Vändning kundfordringar bokslut (kontantmetoden)" in descriptions

  @needs_cutoff_link
  @needs_drill_down
  async def test_lists_an_opening_balance_dated_inside_the_period_and_not_one_on_its_first_day_as_the_figure_counts_them(self, session: AsyncSession) -> None:
    ledger = await seed_ledger(session)
    descriptions = [line["description"] for line in await drill_down(session, ledger.seeded.company_id, ["2641"])]
    assert "Ingående balans" in descriptions
    assert "Ingående balans vid årets början" not in descriptions

  async def test_leaves_one_door_no_sql_function_beside_the_service(self, session: AsyncSession) -> None:
    overloads = (
      await session.execute(
        text(
          "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
          + " WHERE n.nspname = 'public' AND p.proname IN ('get_vat_ruta_source_lines', 'get_vat_declaration_totals')"
        )
      )
    ).scalar_one()
    assert overloads == 0
