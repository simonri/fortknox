"""lib/bookkeeping/__tests__/gron-teknik-entries.test.ts: skattereduktion för grön teknik books through the same
fakturamodell as ROT/RUT: a receivable on Skatteverket (1513), revenue and utgående moms on the full amount, the
customer owes the rest on 1510.

Worked example: labour 20 000 + material 60 000 kr exkl. moms, solceller, 25 % moms = 100 000 kr inkl. moms, 15 % =
15 000 kr. Travel 1 000 + 250 kr moms on an unflagged row. Total 101 250: debit 1510 86 250, debit 1513 15 000, credit
3001 81 000, credit 2611 20 250.

The proposal and payout/reclaim cases exercise propose-send-lines.ts, propose-payment-lines.ts and rot-rut-entries.ts
(bookkeeping.api.07's subjects, ported early by bookkeeping.api.06).

At f55bc8614 the kontantmetoden payment preview books only the customer's share (bokslutsmetoden: the grön teknik
share and its moms wait for the payout) and the year-end carry, buildDeductionCarryLines (invoice-lines.ts), names
Skatteverket's share. Those cases are strict xfails behind propose-payment-lines.ts (bookkeeping.delta.22) and
invoice-lines.ts (bookkeeping.delta.21); vat-entries runs unmocked, as at head.
"""

from decimal import Decimal as D
from typing import Any

import pytest
from api.bookkeeping.invoice_entries import create_credit_note_journal_entry, create_invoice_cash_entry, create_invoice_journal_entry
from api.bookkeeping.propose_payment_lines import propose_payment_lines
from api.bookkeeping.propose_send_lines import propose_send_lines
from api.bookkeeping.rot_rut_entries import create_rot_rut_payout_entry, create_rot_rut_reclaim_entry
from api.money import js_math_round, to_double
from api.tests.bookkeeping.invoice_fakes import Captured
from api.tests.port_manifest import behind_pin

pytestmark = pytest.mark.asyncio

PAYMENT_LINES_HEAD = behind_pin("files", "src/lib/bookkeeping/propose-payment-lines.ts", "the cash preview books the customer's share only")
INVOICE_LINES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-lines.ts", "buildDeductionCarryLines")


def item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-labour",
    "invoice_id": "inv-1",
    "sort_order": 0,
    "line_type": "product",
    "description": "Montage",
    "quantity": 1,
    "unit": "st",
    "unit_price": 20000,
    "line_total": 20000,
    "vat_rate": 25,
    "vat_amount": 5000,
    "deduction_type": "gron_teknik",
    "deduction_amount": 3750,
    "labor_hours": 24,
    "work_type": "INSTALLATION_SOLCELLER",
    **overrides,
  }


def items(sign: int = 1) -> list[dict[str, Any]]:
  return [
    item(quantity=sign, line_total=sign * 20000, vat_amount=sign * 5000),
    item(
      id="item-material",
      sort_order=1,
      description="Solpaneler och växelriktare",
      quantity=sign,
      unit_price=60000,
      line_total=sign * 60000,
      vat_amount=sign * 15000,
      deduction_amount=11250,
      labor_hours=None,
    ),
    item(
      id="item-travel",
      sort_order=2,
      description="Resa",
      quantity=sign,
      unit_price=1000,
      line_total=sign * 1000,
      vat_amount=sign * 250,
      deduction_type=None,
      deduction_amount=0,
      labor_hours=None,
      work_type=None,
    ),
  ]


def invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "inv-1",
    "invoice_number": "1001",
    "invoice_date": "2026-09-15",
    "due_date": "2026-10-15",
    "currency": "SEK",
    "exchange_rate": None,
    "subtotal": 81000,
    "subtotal_sek": 81000,
    "vat_amount": 20250,
    "vat_amount_sek": 20250,
    "total": 101250,
    "total_sek": 101250,
    "vat_treatment": "standard_25",
    "vat_rate": 25,
    "moms_ruta": "05",
    "status": "sent",
    "credited_invoice_id": None,
    "document_type": "invoice",
    "deduction_total": 15000,
    "items": items(),
    **overrides,
  }


def by_account(input_: dict[str, Any], account: str) -> list[dict[str, Any]]:
  return [line for line in input_["lines"] if line["account_number"] == account]


def side_sum(lines: list[dict[str, Any]], side: str) -> D:
  total = 0.0
  for line in lines:
    total = total + to_double(line[side])
  return D(repr(js_math_round(total * 100) / 100))


# ── createInvoiceJournalEntry / createCreditNoteJournalEntry / createInvoiceCashEntry ───────────────────────────


async def test_books_1513_per_flagged_line_at_15_percent(captured: Captured) -> None:
  await create_invoice_journal_entry(None, "company-1", "user-1", invoice())  # type: ignore[arg-type]
  input_ = captured.input
  lines1513 = by_account(input_, "1513")
  assert [line["debit_amount"] for line in lines1513] == [3750, 11250]
  assert all(line["line_description"] == "Skattereduktion grön teknik faktura 1001" for line in lines1513)
  assert side_sum(by_account(input_, "1510"), "debit_amount") == 86250
  assert side_sum(by_account(input_, "3001"), "credit_amount") == 81000
  assert side_sum(by_account(input_, "2611"), "credit_amount") == 20250
  assert side_sum(input_["lines"], "debit_amount") == side_sum(input_["lines"], "credit_amount")
  assert side_sum(input_["lines"], "debit_amount") == 101250


async def test_takes_50_percent_for_laddpunkt_and_lagring_from_the_installation_type(captured: Captured) -> None:
  await create_invoice_journal_entry(  # type: ignore[arg-type]
    None,
    "company-1",
    "user-1",
    invoice(
      subtotal=16000,
      vat_amount=4000,
      total=20000,
      deduction_total=10000,
      items=[item(unit_price=16000, line_total=16000, vat_amount=4000, work_type="INSTALLATION_LADDPUNKT", deduction_amount=10000)],
    ),
  )
  input_ = captured.input
  assert side_sum(by_account(input_, "1513"), "debit_amount") == 10000
  assert side_sum(by_account(input_, "1510"), "debit_amount") == 10000


async def test_a_credit_note_reverses_the_same_1513_amount(captured: Captured) -> None:
  await create_credit_note_journal_entry(  # type: ignore[arg-type]
    None,
    "company-1",
    "user-1",
    invoice(
      invoice_number="KR-1002",
      credited_invoice_id="inv-1",
      subtotal=-81000,
      vat_amount=-20250,
      total=-101250,
      total_sek=-101250,
      subtotal_sek=-81000,
      vat_amount_sek=-20250,
      items=items(-1),
    ),
  )
  input_ = captured.input
  assert side_sum(by_account(input_, "1513"), "credit_amount") == 15000
  assert by_account(input_, "1513")[0]["line_description"] == "Skattereduktion grön teknik kreditfaktura KR-1002"
  assert side_sum(by_account(input_, "1510"), "credit_amount") == 86250
  assert side_sum(input_["lines"], "debit_amount") == side_sum(input_["lines"], "credit_amount")


async def test_kontantmetoden_the_bank_gets_the_customer_share_1513_the_reduction(captured: Captured) -> None:
  await create_invoice_cash_entry(None, "company-1", "user-1", invoice(), "2026-09-20", "enskild_firma", None, "1930")  # type: ignore[arg-type]
  input_ = captured.input
  assert side_sum(by_account(input_, "1930"), "debit_amount") == 86250
  assert side_sum(by_account(input_, "1513"), "debit_amount") == 15000
  assert side_sum(by_account(input_, "3001"), "credit_amount") == 81000
  assert side_sum(input_["lines"], "debit_amount") == side_sum(input_["lines"], "credit_amount")


# ── Proposals (propose-send-lines.ts / propose-payment-lines.ts) ────────────────────────────────────────


def _proposal_invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "invoice-1",
    "invoice_number": "1001",
    "total": 101250,
    "total_sek": None,
    "subtotal": 81000,
    "subtotal_sek": None,
    "vat_amount": 20250,
    "vat_amount_sek": None,
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "items": items(),
    **overrides,
  }


async def test_the_send_preview_splits_the_receivable_the_same_way(captured: Captured) -> None:
  lines = propose_send_lines({"invoice": _proposal_invoice(), "entityType": "aktiebolag"})
  lines1513 = [line for line in lines if line["account_number"] == "1513"]
  assert [line["debit_amount"] for line in lines1513] == ["3750", "11250"]
  assert lines1513[0]["line_description"] == "Skattereduktion grön teknik faktura 1001"
  assert next(line for line in lines if line["account_number"] == "1510")["debit_amount"] == "86250"


@PAYMENT_LINES_HEAD
async def test_the_cash_method_payment_preview_books_the_customers_share_only_the_gron_teknik_share_waits_for_the_payout(
  captured: Captured,
) -> None:
  lines = propose_payment_lines(
    {"invoice": _proposal_invoice(deduction_total=15000), "accountingMethod": "cash", "entityType": "aktiebolag", "paymentAccount": "1930"}
  )
  # Bokslutsmetoden (ML 2023:200 7 kap. 16 §): 15 000 kr reduktion holds 3 000 kr moms (12 000 + 3 000), booked when
  # Skatteverket pays.
  assert next(line for line in lines if line["account_number"] == "1930")["debit_amount"] == "86250"
  assert [line for line in lines if line["account_number"] == "1513"] == []
  assert next(line for line in lines if line["account_number"] == "3001")["credit_amount"] == "69000"
  assert next(line for line in lines if line["account_number"] == "2611")["credit_amount"] == "17250"


@INVOICE_LINES_HEAD
async def test_skatteverkets_share_names_its_kind_on_the_year_end_carry_gron_teknik_and_rot_on_a_rot_invoice(captured: Captured) -> None:
  from api.bookkeeping import invoice_lines

  build_deduction_carry_lines = invoice_lines.build_deduction_carry_lines  # type: ignore[attr-defined]
  carry = build_deduction_carry_lines(invoice(items=items()), "aktiebolag")
  legs1513 = [line for line in carry if line["account_number"] == "1513"]
  assert [leg["debit_amount"] for leg in legs1513] == [3750, 11250]
  for leg in legs1513:
    assert leg["line_description"] == "Skattereduktion grön teknik faktura 1001"
  revenue = next(line for line in carry if line["account_number"] == "3001")
  assert (revenue["credit_amount"], revenue["line_description"]) == (12000, "Försäljning faktura 1001, skattereduktion grön teknik")
  assert next(line for line in carry if line["account_number"] == "2611")["credit_amount"] == 3000

  rot = build_deduction_carry_lines(
    invoice(
      total=12500,
      subtotal=10000,
      vat_amount=2500,
      items=[item(unit_price=10000, line_total=10000, vat_amount=2500, deduction_type="rot", work_type="EL")],
    ),
    "aktiebolag",
  )
  assert next(line for line in rot if line["account_number"] == "1513")["line_description"] == "ROT-avdrag faktura 1001"


# ── Payout and reclaim vouchers (rot-rut-entries.ts) ────────────────────────────────────────────────────


async def test_the_payout_voucher_text(captured: Captured) -> None:
  await create_rot_rut_payout_entry(
    None,  # type: ignore[arg-type]
    "company-1",
    "user-1",
    {
      "requestId": "req-1",
      "requestName": "GT 2026-10",
      "deductionType": "gron_teknik",
      "paymentDate": "2026-10-10",
      "amount": 15000,
      "oreRounding": 0.4,
      "bankAccount": "1930",
    },
  )
  input_ = captured.input
  assert input_["description"] == "Utbetalning skattereduktion grön teknik från Skatteverket (GT 2026-10)"
  assert by_account(input_, "3740")[0]["line_description"] == "Öresavrundning skattereduktion grön teknik (GT 2026-10)"
  assert side_sum(by_account(input_, "1513"), "credit_amount") == D("15000.4")


async def test_the_rot_payout_voucher_text_is_unchanged(captured: Captured) -> None:
  await create_rot_rut_payout_entry(
    None,  # type: ignore[arg-type]
    "company-1",
    "user-1",
    {"requestId": "req-1", "requestName": "ROT 2026-07", "deductionType": "rot", "paymentDate": "2026-07-10", "amount": 3000, "bankAccount": "1930"},
  )
  assert captured.input["description"] == "Utbetalning ROT-avdrag från Skatteverket (ROT 2026-07)"


async def test_the_reclaim_voucher_text(captured: Captured) -> None:
  await create_rot_rut_reclaim_entry(
    None,  # type: ignore[arg-type]
    "company-1",
    "user-1",
    {
      "requestId": "req-1",
      "requestName": "GT 2026-10",
      "deductionType": "gron_teknik",
      "bookingDate": "2026-10-20",
      "legs": [{"invoiceId": "inv-1", "invoiceNumber": "1001", "amount": 2500}],
    },
  )
  input_ = captured.input
  assert input_["description"] == "Nekad skattereduktion grön teknik från Skatteverket (GT 2026-10)"
  assert [[line["account_number"], line["debit_amount"], line["credit_amount"], line["line_description"]] for line in input_["lines"]] == [
    ["1510", 2500, 0, "Nekad skattereduktion grön teknik faktura 1001"],
    ["1513", 0, 2500, "Nekad skattereduktion grön teknik faktura 1001"],
  ]


async def test_the_rut_reclaim_voucher_text_is_unchanged(captured: Captured) -> None:
  await create_rot_rut_reclaim_entry(
    None,  # type: ignore[arg-type]
    "company-1",
    "user-1",
    {
      "requestId": "req-1",
      "requestName": "RUT 2026-07",
      "deductionType": "rut",
      "bookingDate": "2026-07-20",
      "legs": [{"invoiceId": "inv-1", "invoiceNumber": "7", "amount": 100}],
    },
  )
  input_ = captured.input
  assert input_["description"] == "Nekat RUT-avdrag från Skatteverket (RUT 2026-07)"
  assert input_["lines"][0]["line_description"] == "Nekat RUT-avdrag faktura 7"
