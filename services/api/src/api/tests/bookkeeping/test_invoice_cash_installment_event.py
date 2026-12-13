"""lib/bookkeeping/__tests__/invoice-cash-installment-event.test.ts: a pro-rata kontantmetoden installment on the posting
port. Its event is a sale.payment_received that states the installment's own share of the moms and the kronor on its
payment leg, not the whole invoice's moms.

installmentOutputVat (invoice-lines.ts) and createInvoiceCashPartialEntry (invoice-entries.ts) arrive with
bookkeeping.delta.21; the event case also needs the posting port (lib/posting/port.ts, bookkeeping.api.18) and
invoicePaymentBusinessEvent (invoice-business-events.ts, bookkeeping.api.14).
"""

import importlib
from typing import Any

import pytest
from api.tests.port_manifest import behind_pin

INVOICE_LINES_HEAD = behind_pin("files", "src/lib/bookkeeping/invoice-lines.ts", "installmentOutputVat")
# The posting port (bookkeeping.api.18), as test_accruals_route_engine_input.py names it.
POSTING_PORT = "api.bookkeeping.posting_mode.posting_events_mode"

LINES: list[dict[str, Any]] = [
  {"account_number": "1689", "debit_amount": 500, "credit_amount": 0},
  {"account_number": "3001", "debit_amount": 0, "credit_amount": 320},
  {"account_number": "3002", "debit_amount": 0, "credit_amount": 89.29},
  {"account_number": "2611", "debit_amount": 0, "credit_amount": 80},
  {"account_number": "2621", "debit_amount": 0, "credit_amount": 10.71},
]


def _lines(name: str) -> Any:
  return getattr(importlib.import_module("api.bookkeeping.invoice_lines"), name)


class TestInstallmentOutputVat:
  @INVOICE_LINES_HEAD
  def test_sums_the_net_credit_on_the_moms_lines_to_the_ore(self) -> None:
    installment_output_vat = _lines("installment_output_vat")
    assert installment_output_vat(LINES) == 90.71
    assert installment_output_vat([{"account_number": "1930", "debit_amount": 100, "credit_amount": 0}]) == 0


class TestCreateInvoiceCashPartialEntryTheEvent:
  @pytest.mark.needs_stub(POSTING_PORT)
  @pytest.mark.asyncio
  async def test_states_the_installment_not_the_invoice_its_moms_share_and_the_kronor_on_its_payment_leg(self, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.bookkeeping import engine

    port = importlib.import_module("api.bookkeeping.posting_port")
    requests: list[dict[str, Any]] = []

    async def post_journal_entry(request: dict[str, Any]) -> dict[str, Any]:
      requests.append(request)
      return {"id": "je-1", **request["input"]}

    async def find_fiscal_period(*_: Any) -> str:
      return "period-1"

    monkeypatch.setattr(port, "post_journal_entry", post_journal_entry)
    monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
    create_invoice_cash_partial_entry = importlib.import_module("api.bookkeeping.invoice_entries").create_invoice_cash_partial_entry
    await create_invoice_cash_partial_entry(
      {},
      "company-1",
      "user-1",
      "inv-1",
      {"description": "Kontant delbetalning kundfaktura 2026-042", "lines": LINES},
      "2026-09-30",
      lambda: {
        "invoice": {"id": "inv-1", "customer_id": "cust-1", "currency": "SEK", "exchange_rate": None, "vat_treatment": "standard_25"},
        "context": {"settledAmount": 500},
      },
    )
    request = requests[0]
    assert {k: request["input"][k] for k in ("source_type", "source_id", "entry_date", "lines")} == {
      "source_type": "invoice_cash_payment",
      "source_id": "inv-1",
      "entry_date": "2026-09-30",
      "lines": LINES,
    }
    event = request["event"]()
    assert event["kind"] == "sale.payment_received"
    assert event["occurredOn"] == "2026-09-30"
    assert event["subject"] == {"type": "invoice", "id": "inv-1"}
    assert event["party"] == {"type": "customer", "id": "cust-1"}
    assert event["amount"] == 500
    assert event["amountSek"] == 500
    assert len(event["taxAmounts"]) == 1
    assert {k: event["taxAmounts"][0][k] for k in ("tax", "treatment", "amount_sek")} == {"tax": "vat", "treatment": "standard_25", "amount_sek": 90.71}
