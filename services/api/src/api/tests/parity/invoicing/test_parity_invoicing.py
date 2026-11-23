"""invoicing.api.01 against Node (fixtures from docs/port/tools/parity/record_invoicing.py): the quote status helpers and
the quote number preview format (src/lib/invoices/quote-status.ts), and the refresh-exchange-rate route's SEK twin;
invoicing.api.02's self-billed sale draft (record_invoicing_self_billed.py) and the ROT/RUT begäran: the HUS file, the
grön teknik claim and the customer share (record_invoicing_rot_rut_file.py); invoicing.api.03's supplier bank match
plan, batch allocation preview and payment-row backfill planner (record_invoicing_api03.py)."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest
from api.invoices import self_billed_sale
from api.invoices.apply_supplier_payment import plan_supplier_bank_match
from api.invoices.backfill_invoice_payment_rows import plan_invoice_payment_backfill, settlement_sek_from_lines
from api.invoices.batch_allocation_preview import build_batch_allocation_preview
from api.invoices.customer_share import invoice_customer_outstanding
from api.invoices.endpoints import refresh_fx_to_sek
from api.invoices.gron_teknik_claim import evaluate_gron_teknik_claim
from api.invoices.peppol_bis_billing import generate_peppol_bis_billing_invoice
from api.invoices.quote_status import effective_quote_status, format_quote_number, is_quote_expired
from api.invoices.rot_rut_file import build_rot_rut_file
from api.money import from_double
from api.tests.invoicing.conftest import install as install_owner_fakes


def _int(n: Any) -> int:
  # A JSON integer comes back as int; the TS took a number.
  return int(n)


def test_format_quote_number(parity_fixture, assert_parity) -> None:
  assert_parity(format_quote_number, parity_fixture("invoicing/format_quote_number.expected.json.gz"), args=lambda a: [_int(a[0])])


def test_is_quote_expired(parity_fixture, assert_parity) -> None:
  assert_parity(is_quote_expired, parity_fixture("invoicing/is_quote_expired.expected.json.gz"))


def test_effective_quote_status(parity_fixture, assert_parity) -> None:
  assert_parity(effective_quote_status, parity_fixture("invoicing/effective_quote_status.expected.json.gz"))


def test_peppol_bis_billing(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  """Byte-exact UBL (PLAN 4.6) over 660 seeded invoices (record_invoicing_peppol.py), or the same issue list. The luhn
  and IBAN/BIC validators are purchasing stubs, run as their TS behavior while they are."""
  install_owner_fakes(monkeypatch)
  assert_parity(
    lambda case: generate_peppol_bis_billing_invoice(case["invoice"], case["customer"], case["items"], case["company"]),
    parity_fixture("invoicing/peppol_bis_billing.expected.json.gz"),
  )


def test_refresh_fx_to_sek(parity_fixture, assert_parity) -> None:
  # The amount is the PostgREST double and the rate Riksbanken's double: both arrive as JSON numbers.
  assert_parity(refresh_fx_to_sek, parity_fixture("invoicing/refresh_fx_to_sek.expected.json.gz"), args=lambda a: [Decimal(str(a[0])), float(a[1])])


class _NestedSession:
  """The session resolve_self_billed_sale_draft reads through: only begin_nested() is used, the reads are faked."""

  @asynccontextmanager
  async def _nested(self) -> AsyncIterator[None]:
    yield

  def begin_nested(self) -> Any:
    return self._nested()


def _wire(value: Any) -> Any:
  # The port's doubles as the JS numbers they print.
  if isinstance(value, float):
    return from_double(value)
  if isinstance(value, dict):
    return {k: _wire(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_wire(v) for v in value]
  return value


def test_self_billed_sale_draft(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  """resolveSelfBilledSaleDraft over 3,000 seeded drafts: per-line roundOre VAT, the double-summed subtotal, the total,
  the mixed-rate vat_rate and convertToSEK of subtotal / VAT / total, or the same refusal; the customer row and the
  invoice-date rate are the case's. The vat country-code helpers are vat stubs, run as their TS behavior while they
  are."""
  install_owner_fakes(monkeypatch)
  state: dict[str, Any] = {}

  async def select_one(_session: Any, _sql: str, _values: Any) -> Any:
    return state["customer"]

  async def fetch_exchange_rate(_currency: str, day: str, _session: Any) -> Any:
    state["asked_for"] = f"{day}T00:00:00.000Z"
    return state["rate"]

  monkeypatch.setattr(self_billed_sale, "select_one", select_one)
  monkeypatch.setattr(self_billed_sale.riksbanken, "fetch_exchange_rate", fetch_exchange_rate)

  def run(customer: Any, rate: Any, input_: dict[str, Any]) -> dict[str, Any]:
    state.update(customer=customer, rate=rate, asked_for=None)
    loop = asyncio.new_event_loop()
    try:
      resolved = loop.run_until_complete(self_billed_sale.resolve_self_billed_sale_draft(_NestedSession(), "company", input_))  # type: ignore[arg-type]
    finally:
      loop.close()
    if not resolved.ok:
      result: dict[str, Any] = {"ok": False, "failure": resolved.failure}
    else:
      d = resolved.draft
      assert d is not None
      result = {
        "ok": True,
        "draft": {
          "customer": d.customer,
          "items": d.items,
          "subtotal": d.subtotal,
          "vatAmount": d.vat_amount,
          "total": d.total,
          "subtotalSek": d.subtotal_sek,
          "vatAmountSek": d.vat_amount_sek,
          "totalSek": d.total_sek,
          "exchangeRate": d.exchange_rate,
          "exchangeRateDate": d.exchange_rate_date,
          "currency": d.currency,
          "vatTreatment": d.vat_treatment,
          "momsRuta": d.moms_ruta,
          "reverseChargeText": d.reverse_charge_text,
          "vatRate": d.vat_rate,
        },
      }
    return {"result": _wire(result), "rateAskedFor": state["asked_for"]}

  assert_parity(run, parity_fixture("invoicing/self_billed_sale_draft.expected.json.gz"))


def test_rot_rut_file(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  """buildRotRutFile over 1,500 seeded files of ROT and RUT invoices (öre deductions, fractional and out-of-range
  hours, schablon services, fastighet and BRF properties, foreign currencies, mixed payment years, every blocker): the
  exact XML, the ärenden amounts, the blockers and the warnings. The buyer's personnummer is plaintext or does not
  decrypt; decryptPersonnummer is a salary stub, run as its TS behavior while it is."""
  install_owner_fakes(monkeypatch)
  assert_parity(
    lambda params: _wire(build_rot_rut_file(type_=params["type"], name=params["name"], invoices=params["invoices"], today=params["today"])),
    parity_fixture("invoicing/rot_rut_file.expected.json.gz"),
    args=lambda a: [_doubles(a[0])],
  )


def test_gron_teknik_claim(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  """evaluateGronTeknikClaim over 1,500 seeded invoices: per installation type the hours, kostnad, the begärt belopp
  capped by the booked deduction and the type's rate, betalt belopp, övrig kostnad and the warnings, or the blocker."""
  install_owner_fakes(monkeypatch)
  assert_parity(
    lambda invoice, options: _wire(evaluate_gron_teknik_claim(invoice, options.get("today"))),
    parity_fixture("invoicing/gron_teknik_claim.expected.json.gz"),
    args=lambda a: [_doubles(a[0]), a[1]],
  )


def test_invoice_customer_outstanding(parity_fixture, assert_parity) -> None:
  """invoiceCustomerOutstanding (over invoiceCustomerShare) over 3,000 seeded totals, deductions, reclaims and paid
  amounts, credit notes and sub-öre values included."""
  assert_parity(
    invoice_customer_outstanding, parity_fixture("invoicing/invoice_customer_outstanding.expected.json.gz"), args=lambda a: [_doubles(a[0]), _double(a[1])]
  )


def _double(value: Any) -> Any:
  # The recorded JSON numbers as the doubles PostgREST handed the TS.
  return float(value) if isinstance(value, Decimal | int) and not isinstance(value, bool) else value


def _doubles(value: Any) -> Any:
  if isinstance(value, dict):
    return {k: _doubles(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_doubles(v) for v in value]
  return _double(value)


# ── invoicing.api.03 (record_invoicing_api03.py) ─────────────────────────────────────────────────────────────────


def test_plan_supplier_bank_match(parity_fixture, assert_parity) -> None:
  """planSupplierBankMatch over 4,000 seeded bank rows and supplier invoices: the fee split, the overshoot guard, the
  öre band, the SEK and kursdifferens resolution and the kontantmetoden refusals, as the plan or the refusal."""
  assert_parity(plan_supplier_bank_match, parity_fixture("invoicing/plan_supplier_bank_match.expected.json.gz"), args=lambda a: [_doubles(a[0])])


def test_build_batch_allocation_preview(parity_fixture, assert_parity) -> None:
  """buildBatchAllocationPreview over 2,000 seeded batches: the lines in id order, the 3740 and 7960/3960 legs, the fx
  flag and the header, or the throw for an empty, mixed or unbalanced batch."""
  assert_parity(build_batch_allocation_preview, parity_fixture("invoicing/batch_allocation_preview.expected.json.gz"), args=lambda a: [_doubles(a[0])])


def test_plan_invoice_payment_backfill(parity_fixture, assert_parity) -> None:
  """planInvoicePaymentBackfill over 2,000 seeded invoices, vouchers and existing rows: every skip reason and the
  planned row. The amounts go in as the Decimals the database rows carry; exchange_rate passes through to the row."""
  assert_parity(plan_invoice_payment_backfill, parity_fixture("invoicing/invoice_payment_backfill.expected.json.gz"))


def test_settlement_sek_from_lines(parity_fixture, assert_parity) -> None:
  assert_parity(settlement_sek_from_lines, parity_fixture("invoicing/settlement_sek_from_lines.expected.json.gz"), args=lambda a: [_doubles(a[0])])
