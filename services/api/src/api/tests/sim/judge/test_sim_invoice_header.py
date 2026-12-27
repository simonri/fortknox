"""Port of tests/sim/invoice-header.sim.test.ts: an invoice booked from its header, the path a door takes when no items
are loaded. The company's own invoices, stored by the doors that issued them, go through it here. Every entry must balance
and book the VAT the invoice's posted verifikat booked, on the same account. An invoice with VAT on several accounts
cannot: one treatment has one account, so its header stays refused."""

from collections import defaultdict
from typing import Any

import pytest
from api.bookkeeping.engine import validate_balance
from api.bookkeeping.invoice_lines import build_credit_note_lines, build_invoice_cash_lines, build_invoice_registration_lines
from api.bookkeeping.rows import pg_row
from api.tests.sim.judge.readings import COMPANY, STATE
from sqlalchemy import text

pytestmark = pytest.mark.asyncio


async def select(sql: str) -> list[dict[str, Any]]:
  async with COMPANY.doors.session() as session:
    return [pg_row(row) for row in (await session.execute(text(sql), {"c": STATE.company_id})).mappings()]


async def invoices() -> list[dict[str, Any]]:
  return await select("SELECT * FROM invoices WHERE company_id = CAST(:c AS uuid) ORDER BY id")


def balances(lines: list[Any]) -> bool:
  return validate_balance(lines)[0]


async def test_balance_at_the_registration_the_kontantmetod_payment_and_the_credit_note_or_stay_refused() -> None:
  rows = [row for row in await invoices() if row["total"] > 0]
  assert rows

  wrong = []
  for row in rows:
    invoice = {**row, "items": []}
    note = {**invoice, "subtotal": -row["subtotal"], "vat_amount": -row["vat_amount"], "total": -row["total"]}
    registration = balances(build_invoice_registration_lines(invoice, "aktiebolag"))
    payment = balances(build_invoice_cash_lines(invoice, "aktiebolag", None, "1930")["lines"])
    credit = balances(build_credit_note_lines(note, "aktiebolag"))
    # Registration and payment share one answer; a credit note reverses what exists.
    if registration != payment or not credit:
      wrong.append((row["invoice_number"], registration, payment, credit))
  assert wrong == []


async def test_book_the_vat_the_posted_verifikat_booked_on_its_account_or_stay_refused_when_it_took_several() -> None:
  rows = [row for row in await invoices() if row["journal_entry_id"] and row["vat_amount"] > 0]
  assert rows

  posted: defaultdict[str, defaultdict[str, float]] = defaultdict(lambda: defaultdict(float))
  for line in await select("""
    SELECT l.journal_entry_id, l.account_number, l.credit_amount
      FROM journal_entry_lines l
      JOIN invoices i ON i.journal_entry_id = l.journal_entry_id
     WHERE i.company_id = CAST(:c AS uuid) AND i.vat_amount > 0 AND l.account_number LIKE '26%'
  """):
    posted[line["journal_entry_id"]][line["account_number"]] += line["credit_amount"]

  differing: list[tuple[Any, ...]] = []
  for row in rows:
    accounts = posted[row["journal_entry_id"]]
    lines = build_invoice_registration_lines({**row, "items": []}, "aktiebolag")
    if not balances(lines):
      if len(accounts) <= 1:
        differing.append((row["invoice_number"], "refused"))
      continue
    vat_lines = [line for line in lines if line["account_number"].startswith("26")]
    same = len(vat_lines) == len(accounts) and all(abs(float(line["credit_amount"]) - accounts.get(line["account_number"], 0)) < 0.005 for line in vat_lines)
    if not same:
      differing.append((row["invoice_number"], vat_lines, dict(accounts)))
  assert differing == []
