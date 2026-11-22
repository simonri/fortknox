"""invoicing.api.01 against Node (fixtures from docs/port/tools/parity/record_invoicing.py): the quote status helpers and
the quote number preview format (src/lib/invoices/quote-status.ts), and the refresh-exchange-rate route's SEK twin;
invoicing.api.02's self-billed sale draft (record_invoicing_self_billed.py)."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest
from api.invoices import self_billed_sale
from api.invoices.endpoints import refresh_fx_to_sek
from api.invoices.peppol_bis_billing import generate_peppol_bis_billing_invoice
from api.invoices.quote_status import effective_quote_status, format_quote_number, is_quote_expired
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
