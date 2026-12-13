"""lib/bookkeeping/__tests__/propose-send-lines-parity.test.ts: the send dialog's preview is the entry the server books
(buildInvoiceJournalEntryInput for an invoice, createCreditNoteJournalEntry for a credit note), on the shapes the old
hand-kept copy got wrong. The engine's findFiscalPeriod / createJournalEntry are replaced as the TS mocked them."""

from typing import Any

import pytest
from api.bookkeeping.invoice_entries import build_invoice_journal_entry_input, create_credit_note_journal_entry
from api.bookkeeping.propose_send_lines import propose_send_lines
from api.invoices.build_credit_note import build_credit_note_fields, build_credit_note_item
from api.money import to_double
from api.tests.bookkeeping.invoice_fakes import Captured
from api.tests.port_manifest import behind_pin

pytestmark = pytest.mark.asyncio

CREDITED_AMOUNT_HEAD = behind_pin(
  "files", "src/lib/invoices/build-credit-note-item.ts", "a credit note row is the original's with its sign turned (creditedAmount, accounted#58)"
)
CREDIT_NOTE_LINES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-lines.ts", "buildCreditNoteLines books each row on the other side of the original's")


def item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "inv-1",
    "description": "Konsulttjänst",
    "quantity": 1,
    "unit": "st",
    "unit_price": 1000,
    "line_total": 1000,
    "vat_rate": 25,
    "vat_amount": 250,
    "sort_order": 0,
    "created_at": "2026-09-01",
    **overrides,
  }


def invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "inv-1",
    "invoice_number": "2026-042",
    "invoice_date": "2026-09-15",
    "total": 1250,
    "total_sek": None,
    "subtotal": 1000,
    "subtotal_sek": None,
    "vat_amount": 250,
    "vat_amount_sek": None,
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "credited_invoice_id": None,
    "items": [item()],
    **overrides,
  }


def credit_note(original: dict[str, Any], **overrides: Any) -> dict[str, Any]:
  """A credit note as createCreditNoteDraft writes it (buildCreditNoteFields, buildCreditNoteItem)."""
  return {
    **original,
    **build_credit_note_fields(original, original_reference=original.get("invoice_number") or "", reason=None, today="2026-10-19"),
    "id": "cn-1",
    "invoice_number": "KR-2026-007",
    "items": [{**i, **build_credit_note_item("cn-1", i)} for i in (original.get("items") or [])],
    **overrides,
  }


def _number(value: Any) -> float:
  """`Number(x) || 0` for a form string or a booked amount."""
  if value == "" or value is None:
    return 0.0
  n = to_double(value)
  return n if n == n else 0.0


def signature(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [
    {
      "account": line["account_number"],
      "debit": _number(line["debit_amount"]),
      "credit": _number(line["credit_amount"]),
      "description": line.get("line_description") or "",
      "dimensions": line.get("dimensions") or None,
    }
    for line in lines
  ]


def accounts(lines: list[dict[str, Any]]) -> list[str]:
  return [line["account_number"] for line in lines]


def find(lines: list[dict[str, Any]], account: str) -> dict[str, Any]:
  return next(line for line in lines if line["account_number"] == account)


async def booked(inv: dict[str, Any], captured: Captured) -> list[dict[str, Any]]:
  if inv.get("credited_invoice_id"):
    entry = await create_credit_note_journal_entry(None, "company-1", "user-1", inv, "aktiebolag")  # type: ignore[arg-type]
    assert entry is not None
    return entry["lines"]
  input_ = await build_invoice_journal_entry_input(None, "company-1", inv, "aktiebolag")  # type: ignore[arg-type]
  assert input_ is not None
  return input_["lines"]


async def expect_parity(inv: dict[str, Any], captured: Captured) -> list[dict[str, Any]]:
  proposed = propose_send_lines({"invoice": inv, "entityType": "aktiebolag"})
  assert len(proposed) > 0
  assert signature(proposed) == signature(await booked(inv, captured))
  return proposed


async def test_credits_an_item_on_its_own_revenue_account_not_the_vat_rate_default(captured: Captured) -> None:
  proposed = await expect_parity(invoice(items=[item(revenue_account="3041")]), captured)
  assert accounts(proposed) == ["1510", "3041", "2611"]


async def test_goods_delivered_to_another_eu_country_book_3108(captured: Captured) -> None:
  inv = invoice(vat_treatment="reverse_charge", delivery_country="DE", total=1000, vat_amount=0, items=[item(vat_rate=0, vat_amount=0)])
  assert accounts(await expect_parity(inv, captured)) == ["1510", "3108"]


async def test_goods_exported_outside_the_eu_book_3105(captured: Captured) -> None:
  inv = invoice(vat_treatment="export", delivery_country="NO", total=1000, vat_amount=0, items=[item(vat_rate=0, vat_amount=0)])
  assert accounts(await expect_parity(inv, captured)) == ["1510", "3105"]


async def test_items_tagged_differently_keep_their_own_revenue_lines_and_merged_bags(captured: Captured) -> None:
  inv = invoice(
    total=2500,
    subtotal=2000,
    vat_amount=500,
    default_dimensions={"6": "P1"},
    items=[item(id="a", dimensions={"1": "K1"}), item(id="b", dimensions={"1": "K2"})],
  )
  proposed = await expect_parity(inv, captured)
  assert [line.get("dimensions") for line in proposed if line["account_number"] == "3001"] == [{"6": "P1", "1": "K1"}, {"6": "P1", "1": "K2"}]
  assert find(proposed, "1510")["dimensions"] == {"6": "P1"}


async def test_a_negative_row_on_its_own_account_books_as_a_debit(captured: Captured) -> None:
  inv = invoice(
    total=1000,
    subtotal=800,
    vat_amount=200,
    items=[item(), item(id="rabatt", description="Rabatt", revenue_account="3730", unit_price=-200, line_total=-200, vat_amount=-50)],
  )
  proposed = await expect_parity(inv, captured)
  rabatt = find(proposed, "3730")
  assert rabatt["debit_amount"] == "200"
  assert rabatt["credit_amount"] == ""
  for line in proposed:
    assert _number(line["debit_amount"]) >= 0
    assert _number(line["credit_amount"]) >= 0


async def test_rot_1513_per_item_1510_carries_the_customer_share(captured: Captured) -> None:
  # 1 000 labour + 25 % = 1 250; ROT 30 % = 375.
  proposed = await expect_parity(invoice(items=[item(deduction_type="rot", revenue_account="3041")]), captured)
  assert accounts(proposed) == ["1510", "1513", "3041", "2611"]
  assert find(proposed, "1510")["debit_amount"] == "875"


async def test_a_periodiserad_row_previews_the_29xx_interim_account_it_books(captured: Captured) -> None:
  inv = invoice(items=[item(accrual_period_start="2026-10-01", accrual_period_end="2027-09-30")])
  assert accounts(await expect_parity(inv, captured)) == ["1510", "2970", "2611"]


async def test_a_credit_note_reverses_the_original_item_account(captured: Captured) -> None:
  proposed = await expect_parity(credit_note(invoice(items=[item(revenue_account="3041")])), captured)
  assert find(proposed, "3041")["debit_amount"] == "1000"
  assert find(proposed, "1510")["credit_amount"] == "1250"
  assert "3001" not in accounts(proposed)


@CREDITED_AMOUNT_HEAD
@CREDIT_NOTE_LINES_HEAD
async def test_a_credit_note_credits_back_a_rabatt_row_the_original_debited(captured: Captured) -> None:
  # accounted#58
  inv = credit_note(
    invoice(
      total=1000,
      subtotal=800,
      vat_amount=200,
      items=[item(), item(id="rabatt", description="Rabatt", revenue_account="3730", unit_price=-200, line_total=-200, vat_amount=-50)],
    )
  )
  proposed = await expect_parity(inv, captured)
  rabatt = find(proposed, "3730")
  assert (rabatt["debit_amount"], rabatt["credit_amount"]) == ("", "200")
  assert find(proposed, "2611")["debit_amount"] == "200"
  assert find(proposed, "1510")["credit_amount"] == "1000"


async def test_a_credit_note_on_a_periodiserad_row_reverses_the_29xx_interim_account(captured: Captured) -> None:
  inv = credit_note(invoice(items=[item(accrual_period_start="2026-10-01", accrual_period_end="2027-09-30")]))
  assert accounts(await expect_parity(inv, captured)) == ["2970", "2611", "1510"]


async def test_a_credit_note_of_goods_abroad_reverses_3108_with_item_bags(captured: Captured) -> None:
  inv = credit_note(
    invoice(
      vat_treatment="reverse_charge",
      delivery_country="DE",
      total=1000,
      vat_amount=0,
      default_dimensions={"6": "P1"},
      items=[item(vat_rate=0, vat_amount=0, dimensions={"1": "K1"})],
    )
  )
  proposed = await expect_parity(inv, captured)
  assert find(proposed, "3108")["dimensions"] == {"6": "P1", "1": "K1"}


async def test_eur_with_a_rate_converts_every_leg_the_way_the_server_does(captured: Captured) -> None:
  proposed = await expect_parity(invoice(currency="EUR", exchange_rate=11.5, items=[item(revenue_account="3041")]), captured)
  assert find(proposed, "1510")["debit_amount"] == "14375"


async def test_an_invoice_without_items_proposes_the_header_fallback_the_server_books(captured: Captured) -> None:
  assert accounts(await expect_parity(invoice(items=[]), captured)) == ["1510", "3001", "2611"]
