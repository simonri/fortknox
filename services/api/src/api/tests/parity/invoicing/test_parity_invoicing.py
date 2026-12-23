"""invoicing.api.01 against Node (fixtures from docs/port/tools/parity/record_invoicing.py): the quote status helpers and
the quote number preview format (src/lib/invoices/quote-status.ts), and the refresh-exchange-rate route's SEK twin;
invoicing.api.02's self-billed sale draft (record_invoicing_self_billed.py) and the ROT/RUT begäran: the HUS file, the
grön teknik claim and the customer share (record_invoicing_rot_rut_file.py); invoicing.api.03's supplier bank match
plan, batch allocation preview and payment-row backfill planner (record_invoicing_api03.py); invoicing.api.07's
dröjsmålsränta (record_invoicing_api07.py); invoicing.api.12's supplier invoice matcher (record_invoicing_api12.py)."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest
from api.invoices import build_invoice_write, match_payment_plan, self_billed_sale
from api.invoices.apply_supplier_payment import plan_supplier_bank_match
from api.invoices.backfill_invoice_payment_rows import plan_invoice_payment_backfill, settlement_sek_from_lines
from api.invoices.batch_allocation_preview import build_batch_allocation_preview
from api.invoices.customer_share import invoice_customer_outstanding
from api.invoices.editor_payment_summary import build_editor_payment_summary, describe_editor_payment_summary, payment_reason, payment_terms_texts
from api.invoices.editor_voucher_preview import propose_credit_note_send_lines, propose_draft_send_lines
from api.invoices.gron_teknik_claim import evaluate_gron_teknik_claim
from api.invoices.gron_teknik_file import build_gron_teknik_file
from api.invoices.late_payment_interest import calculate_late_payment_interest
from api.invoices.peppol_bis_billing import generate_peppol_bis_billing_invoice
from api.invoices.quote_status import effective_quote_status, format_quote_number, is_quote_expired
from api.invoices.rot_rut_file import build_rot_rut_file
from api.invoices.supplier_invoice_matching import find_supplier_invoice_match
from api.invoices.vat_rules import EXPORT_GOODS_NOTICE_SV, EXPORT_SERVICES_NOTICE_SV, LEGACY_EXPORT_NOTICE_SV
from api.money import from_double
from api.salary import service as salary_service
from api.tests.invoicing.conftest import install as install_owner_fakes
from api.tests.parity.conftest import UNDEFINED

# The fixture was recorded at the previous pin (b0b481b9d); ledger.delta.02 brought currency-utils.ts to the f55bc8614
# pin (sekOfForeign: one decimal öre rounding of amount x rate, roundOre on a stored SEK amount), which moves foreign
# amounts on a half öre. invoicing re-records it at its delta (FOLLOWUPS).
STALE_PIN = "invoicing fixture recorded at b0b481b9d; currency-utils is at the f55bc8614 pin until invoicing re-records it"


def _notice_at_fixture_pin(notice: str | None) -> str | None:
  """The two export notices of the f55bc8614 pin as the one notice the b0b481b9d fixtures were recorded with, until the
  chunk that owns build-invoice-write.ts re-records them."""
  return LEGACY_EXPORT_NOTICE_SV if notice in (EXPORT_GOODS_NOTICE_SV, EXPORT_SERVICES_NOTICE_SV) else notice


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
  """Byte-exact UBL (PLAN 4.6) over 1,088 seeded invoices (record_invoicing_peppol.py), or the same issue list. The luhn
  and IBAN/BIC validators are purchasing stubs, run as their TS behavior while they are."""
  install_owner_fakes(monkeypatch)
  assert_parity(
    lambda case: generate_peppol_bis_billing_invoice(case["invoice"], case["customer"], case["items"], case["company"], preview=case.get("preview") is True),
    parity_fixture("invoicing/peppol_bis_billing.expected.json.gz"),
  )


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
  """resolveSelfBilledSaleDraft over 3,000 seeded drafts: the VAT per rate on the summed base or as stated, spread
  over the lines, the total, the mixed-rate vat_rate and sekOfForeign of subtotal / VAT / total, or the same refusal; the customer row and the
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


class _BuildWriteSession:
  """What build_invoice_write_data reads, from the case's world: the company_settings row, the active class 1-3
  accounts and the company's articles."""

  def __init__(self, world: dict[str, Any]) -> None:
    self.world = world

  @asynccontextmanager
  async def _nested(self) -> AsyncIterator[None]:
    yield

  def begin_nested(self) -> Any:
    return self._nested()

  async def execute(self, statement: Any, params: dict[str, Any]) -> Any:
    sql = str(statement)
    settings = self.world["settings"]

    class _Result:
      def __init__(self, scalar: Any = None, rows: list[Any] | None = None) -> None:
        self._scalar, self._rows = scalar, rows or []

      def scalar_one_or_none(self) -> Any:
        return self._scalar

      def scalars(self) -> list[Any]:
        return self._rows

    if "FROM company_settings" in sql:
      column = "vat_registered" if "SELECT vat_registered" in sql else "accounting_method"
      return _Result(scalar=None if settings is None else settings.get(column))
    if "FROM chart_of_accounts" in sql:
      return _Result(rows=[a for a in params["a"] if a in self.world["accounts"]])
    if "FROM articles" in sql:
      return _Result(rows=[a for a in params["ids"] if a in self.world["articles"]])
    raise AssertionError(f"unexpected read: {sql}")


def _floats(value: Any) -> Any:
  # The recorded inputs are JS numbers: doubles, as the validated request body hands them over.
  if isinstance(value, Decimal):
    return float(value)
  if isinstance(value, dict):
    return {k: _floats(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_floats(v) for v in value]
  return value


def test_build_invoice_write(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  """buildInvoiceWriteData over 4,000 seeded writes (record_invoicing_build_invoice_write.py): every document type,
  customer type and VAT override, momsregistrerad or not, mixed and refused rates, sub-öre lines and discounts, text
  rows, account and article overrides, periodisering, ROT / RUT / grön teknik with every personnummer source, SEK and
  foreign currencies through convertToSEK: the invoice row, the item rows and the warnings, or the same refusal. A
  freshly encrypted personnummer is compared as its plaintext. The vat and salary helpers are owner stubs, run as their
  TS behavior while they are."""
  install_owner_fakes(monkeypatch)
  state: dict[str, Any] = {}

  async def fetch_exchange_rate(_currency: str, day: str, _session: Any) -> Any:
    state["asked_for"] = f"{day}T00:00:00.000Z"
    return state["rate"]

  monkeypatch.setattr(build_invoice_write.riksbanken, "fetch_exchange_rate", fetch_exchange_rate)

  def run(world: Any, rate: Any, params: dict[str, Any]) -> dict[str, Any]:
    state.update(rate=rate, asked_for=None)
    params = _floats(params)
    existing = params.get("existingPersonnummer")
    loop = asyncio.new_event_loop()
    try:
      built = loop.run_until_complete(
        build_invoice_write.build_invoice_write_data(
          _BuildWriteSession(world),  # type: ignore[arg-type]
          company_id="company",
          customer=params["customer"],
          document_type=params["documentType"],
          input_=params["input"],
          existing_personnummer=existing,
          existing_vat_override=params.get("existingVatOverride"),
        )
      )
    finally:
      loop.close()
    if not built.ok:
      result: dict[str, Any] = {"ok": False, "code": built.code}
      if built.details is not None:
        result["details"] = built.details
    else:
      fields = dict(built.invoice_fields)
      fields["reverse_charge_text"] = _notice_at_fixture_pin(fields["reverse_charge_text"])
      encrypted = fields["deduction_personnummer_encrypted"]
      if encrypted and encrypted != (existing or {}).get("encrypted"):
        fields["deduction_personnummer_encrypted"] = f"ENC({salary_service.decrypt_personnummer(encrypted)})"
      result = {"ok": True, "invoiceFields": fields, "items": built.items, "warnings": built.warnings}
    return {"result": _wire(result), "rateAskedFor": state["asked_for"]}

  assert_parity(run, parity_fixture("invoicing/build_invoice_write.expected.json.gz"))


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


def test_gron_teknik_file(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  """buildGronTeknikFile over 600 seeded files: the ärenden per installation type, the XML, blockers and warnings."""
  install_owner_fakes(monkeypatch)
  assert_parity(
    lambda params: _wire(build_gron_teknik_file(name=params["name"], utforare=params["utforare"], invoices=params["invoices"], today=params["today"])),
    parity_fixture("invoicing/gron_teknik_file.expected.json.gz"),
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


# ── invoicing.api.05 (record_invoicing_editor.py) ────────────────────────────────────────────────────────────────


def _js_args(value: Any) -> Any:
  """The recorded JS values as the port takes them: numbers as doubles, an undefined key left out."""
  if isinstance(value, dict):
    return {k: _js_args(v) for k, v in value.items() if v is not UNDEFINED}
  if isinstance(value, list):
    return [_js_args(v) for v in value]
  if isinstance(value, Decimal):
    return float(value)
  return value


# At f55bc8614 an unsaved preview books each ROT / RUT claim in whole kronor (computeLineDeductions, bookkeeping.delta.21).
@pytest.mark.xfail(strict=True, reason=STALE_PIN)
def test_editor_draft_send_lines(parity_fixture, assert_parity) -> None:
  """proposeDraftSendLines over 1,500 seeded editor forms: cleared, absent and string numbers, text rows, sub-öre
  quantities, prices and discounts, rates falling back to the customer's, every treatment, momsregistrerad or not,
  ROT / RUT / grön teknik rows, foreign currencies: the proposed FormLine rows, or the same throw."""
  assert_parity(propose_draft_send_lines, parity_fixture("invoicing/editor_draft_send_lines.expected.json.gz"), args=lambda a: [_js_args(a[0])])


@pytest.mark.xfail(strict=True, reason=STALE_PIN)
def test_editor_credit_note_send_lines(parity_fixture, assert_parity) -> None:
  """proposeCreditNoteSendLines over 800 seeded originals: SEK and foreign with and without SEK twins or a rate,
  unnumbered and imported originals, deductions, dimension bags."""
  assert_parity(
    propose_credit_note_send_lines,
    parity_fixture("invoicing/editor_credit_note_send_lines.expected.json.gz"),
    args=lambda a: [_js_args(a[0]), _js_args(a[1])],
  )


_EDITOR_REASON_CONTEXTS = [
  {"lang": "sv", "showOcr": True},
  {"lang": "sv", "showOcr": False},
  {"lang": "en", "showOcr": True},
  {"lang": "en", "showOcr": False},
]


def test_editor_payment_summary(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  """buildEditorPaymentSummary over 1,500 seeded editors (invoicing_editor_oracle.ts#paymentSummary): the projected
  summary, the line describeEditorPaymentSummary makes of it, paymentReason under every {lang, showOcr} and
  paymentTermsTexts. purchasing's luhn helpers are owner stubs, run as their TS behavior while they are."""
  install_owner_fakes(monkeypatch)

  def run(input_: dict[str, Any]) -> dict[str, Any]:
    summary = build_editor_payment_summary(input_)
    qr = summary.qr
    return {
      "summary": {
        "bankName": summary.bank_name,
        "methods": [{"key": row.key, "label": row.label, "value": row.value, "emphasis": row.emphasis} for row in summary.methods],
        "reference": summary.reference,
        "paymentLink": summary.payment_link,
        "qr": {"kind": qr.kind, "mode": qr.mode, "caption": qr.caption, "payload": qr.payload, "amount": qr.amount, "reason": qr.reason},
        "payeeMissing": summary.payee_missing,
        "storedAccountUsable": summary.stored_account_usable,
      },
      "parts": describe_editor_payment_summary(summary),
      "reasons": [payment_reason(summary, ctx) for ctx in _EDITOR_REASON_CONTEXTS],
      "terms": payment_terms_texts(input_["settings"]),
    }

  assert_parity(run, parity_fixture("invoicing/editor_payment_summary.expected.json.gz"), args=lambda a: [_js_args(a[0])])


def test_late_payment_interest(parity_fixture, assert_parity) -> None:
  """calculateLatePaymentInterest over 3,264 seeded amounts, due and as-of dates and overrides (the doubles of a JSON
  number arrive as Decimal, as a numeric column would); a negative amount is the throw."""

  def run(case: dict[str, Any]) -> dict[str, Any]:
    result = calculate_late_payment_interest(case["overdueAmount"], case["dueDate"], case["asOfDate"], case.get("overrideRate"))
    return {"rate": result.rate, "amount": result.amount, "fromDate": result.from_date, "days": result.days}

  assert_parity(run, parity_fixture("invoicing/late_payment_interest.expected.json.gz"))


def test_supplier_invoice_match(parity_fixture, assert_parity) -> None:
  """findSupplierInvoiceMatch over 5,000 seeded bank rows and supplier invoice pools (the doubles arrive as Decimal, as
  a numeric column would); the oracle reduces the matched invoice to its id."""

  def run(transaction: dict[str, Any], invoices: list[dict[str, Any]]) -> dict[str, Any] | None:
    match = find_supplier_invoice_match(transaction, invoices)
    if match is None:
      return None
    result = {"id": match["supplierInvoice"]["id"], "confidence": from_double(match["confidence"]), "matchMethod": match["matchMethod"]}
    # An unset `ambiguous` is undefined in the TS: the key is left out.
    return {**result, "ambiguous": match["ambiguous"]} if "ambiguous" in match else result

  assert_parity(run, parity_fixture("invoicing/supplier_invoice_match.expected.json.gz"))


def test_match_payment_plan(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  """planTransactionInvoiceMatch over 4,006 seeded transactions and invoices (the doubles arrive as Decimal, as the
  numeric columns would): the tx/invoice currency pairs, amount_sek and exchange_rate presence, txAbsSek through
  resolveSekAmount and js_round2, the payment-day rate (SEK answers 1 unread; present, zero, missing or failing), the
  four-decimal paidInInvoiceCurrency, the pure-SEK öre absorption and plan_invoice_payment's plan or overshoot details,
  and the day the rate was asked for."""
  state: dict[str, Any] = {}

  async def fetch_exchange_rate(currency: str, day: str | None, _session: Any) -> Any:
    if currency == "SEK":
      return {"currency": "SEK", "rate": 1, "date": "today"}
    state["asked_for"] = day
    rate = state["rates"].get(currency)
    if rate == "throw":
      raise RuntimeError("Riksbanken unavailable")
    if rate is None:
      return None
    return {"currency": currency, "rate": rate, "date": day}

  monkeypatch.setattr(match_payment_plan.riksbanken, "fetch_exchange_rate", fetch_exchange_rate)

  def run(rates: dict[str, Any], transaction: dict[str, Any], invoice: dict[str, Any]) -> dict[str, Any]:
    state.update(rates=rates, asked_for=None)
    loop = asyncio.new_event_loop()
    try:
      result = loop.run_until_complete(match_payment_plan.plan_transaction_invoice_match(None, transaction, invoice))  # type: ignore[arg-type]
    finally:
      loop.close()
    return {"result": _wire(result), "rateAskedFor": state["asked_for"]}

  assert_parity(run, parity_fixture("invoicing/match_payment_plan.expected.json.gz"))
