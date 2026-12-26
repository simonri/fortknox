"""Port of src/extensions/general/arcim-migration/__tests__/entity-mapper-fx.test.ts: the SEK conversion of migrated
invoices. The rate comes from the invoice's own issue date, and one that cannot be established is reported, never nulled
in silence and never 1:1. build_fx_rate_index runs on a real session with Riksbanken's fetch replaced, as in the TS."""

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from api.currency import riksbanken
from api.migration_providers.entity_mapper import FxUnresolved, MappedInvoice, build_fx_rate_index, map_sales_invoice, map_supplier_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

PARTY: dict[str, Any] = {"name": "Motpart AB", "identifications": []}


def _dto(currency: str = "SEK", issue_date: str = "2024-03-15") -> dict[str, Any]:
  def money(value: int) -> dict[str, Any]:
    return {"value": value, "currencyCode": currency}

  line = {"id": "1", "lineExtensionAmount": money(1000), "taxPercent": 25, "taxAmount": money(250)}
  return {
    "id": "inv-1",
    "invoiceNumber": "F-100",
    "issueDate": issue_date,
    "dueDate": "2024-04-15",
    "currencyCode": currency,
    "status": "sent",
    "supplier": PARTY,
    "customer": PARTY,
    "lines": [line | {"description": "Konsultarvode"}],
    "taxTotal": {"taxAmount": money(250)},
    "legalMonetaryTotal": {"lineExtensionAmount": money(1000), "payableAmount": money(1250)},
    "paymentStatus": {"paid": False, "balance": money(1250)},
  }


def _supplier_dto(currency: str = "SEK", issue_date: str = "2024-03-15") -> dict[str, Any]:
  dto = _dto(currency, issue_date)
  dto["lines"][0] |= {"description": "Licens", "accountNumber": "5420"}
  return dto | {"status": "booked", "buyer": PARTY}


def _sales(currency: str = "SEK", issue_date: str = "2024-03-15", rates: Any = None) -> MappedInvoice:
  return map_sales_invoice(_dto(currency, issue_date), "user-1", "company-1", "customer-1", rates)


def _supplier(currency: str = "SEK", issue_date: str = "2024-03-15", rates: Any = None) -> MappedInvoice:
  return map_supplier_invoice(_supplier_dto(currency, issue_date), "user-1", "company-1", "supplier-1", rates)


def _rate(rate: str, day: str) -> dict[str, dict[str, Any]]:
  return {f"EUR|{day}": {"currency": "EUR", "rate": Decimal(rate), "date": day}}


class TestInvoiceItemVatRateUnits:
  def test_keeps_customer_items_in_percent_and_supplier_items_in_decimal_fractions(self) -> None:
    assert _sales().items[0]["vat_rate"] == 25
    assert _supplier().items[0]["vat_rate"] == Decimal("0.25")

  def test_preserves_a_foreign_supplier_rate_while_converting_its_unit(self) -> None:
    dto = _supplier_dto()
    dto["lines"][0]["taxPercent"] = 19
    assert map_supplier_invoice(dto, "user-1", "company-1", "supplier-1").items[0]["vat_rate"] == Decimal("0.19")


class _Riksbanken:
  def __init__(self) -> None:
    self.asked: list[tuple[str, date, Any]] = []
    self.answer: Callable[[str, date], Any] = lambda _currency, _day: None

  async def fetch(self, currency: str, day: date, session: Any = None) -> Any:
    self.asked.append((currency, day, session))
    return self.answer(currency, day)


@pytest.fixture
def bank(monkeypatch: pytest.MonkeyPatch) -> _Riksbanken:
  fake = _Riksbanken()
  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fake.fetch)
  return fake


@pytest.mark.asyncio
class TestBuildFxRateIndex:
  async def test_fetches_the_rate_for_each_document_date_and_caches_per_pair(self, session: AsyncSession, bank: _Riksbanken) -> None:
    bank.answer = lambda currency, day: {"currency": currency, "rate": Decimal("11.5"), "date": day.isoformat()}
    index = await build_fx_rate_index(
      session,
      [
        {"currencyCode": "EUR", "issueDate": "2024-03-15"},
        {"currencyCode": "EUR", "issueDate": "2024-03-15"},
        {"currencyCode": "EUR", "issueDate": "2022-11-02"},
        {"currencyCode": "SEK", "issueDate": "2024-03-15"},
      ],
    )
    # One fetch per pair, for the document's own date, with the session so the exchange_rates cache is consulted.
    assert bank.asked == [("EUR", date(2024, 3, 15), session), ("EUR", date(2022, 11, 2), session)]
    assert index["EUR|2024-03-15"]["rate"] == Decimal("11.5")
    assert index["EUR|2022-11-02"]["rate"] == Decimal("11.5")

  async def test_leaves_a_pair_unset_when_the_rate_cannot_be_fetched(self, session: AsyncSession, bank: _Riksbanken) -> None:
    assert await build_fx_rate_index(session, [{"currencyCode": "EUR", "issueDate": "2024-03-15"}]) == {}
    assert len(bank.asked) == 1

  async def test_skips_currencies_with_no_riksbanken_series(self, session: AsyncSession, bank: _Riksbanken) -> None:
    assert await build_fx_rate_index(session, [{"currencyCode": "JPY", "issueDate": "2024-03-15"}]) == {}
    assert bank.asked == []

  async def test_a_fetch_that_fails_costs_only_its_own_pair(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetch(currency: str, day: date, session: AsyncSession) -> Any:
      if day.year == 2024:
        await session.execute(text("SELECT 1 / 0"))
      return {"currency": currency, "rate": Decimal(0 if day.year == 2023 else 11), "date": day.isoformat()}

    monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetch)
    # 30 February 2022 rolls over to 2 March as `new Date` does; the key stays the document's.
    days = ["2024-03-15", "2023-01-02", "2022-02-30T10:00:00", "2022-13-01", "15/3 2022", None]
    index = await build_fx_rate_index(session, [{"currencyCode": "eur", "issueDate": day} for day in days])
    assert index == {"EUR|2022-02-30": {"currency": "EUR", "rate": Decimal(11), "date": "2022-03-02"}}
    assert await session.scalar(text("SELECT 1")) == 1


@pytest.mark.parametrize("map_", [_sales, _supplier], ids=["map_sales_invoice", "map_supplier_invoice"])
class TestSekConversion:
  def test_a_sek_invoice_has_no_rate_and_its_sek_amounts_equal_its_own(self, map_: Callable[..., MappedInvoice]) -> None:
    mapped = map_()
    row = mapped.invoice
    assert (row["exchange_rate"], row["exchange_rate_date"], mapped.fx_unresolved) == (None, None, None)
    assert (row["subtotal_sek"], row["vat_amount_sek"], row["total_sek"]) == (1000, 250, 1250)

  def test_a_eur_invoice_with_a_resolved_rate_is_converted(self, map_: Callable[..., MappedInvoice]) -> None:
    mapped = map_("EUR", rates=_rate("11.32", "2024-03-15"))
    row = mapped.invoice
    assert (row["currency"], row["exchange_rate"], row["exchange_rate_date"]) == ("EUR", Decimal("11.32"), "2024-03-15")
    assert (row["subtotal_sek"], row["vat_amount_sek"], row["total_sek"]) == (11320, 2830, 14150)
    assert (row["subtotal"], row["total"]) == (1000, 1250)
    assert mapped.fx_unresolved is None

  def test_uses_the_rate_for_the_invoice_date(self, map_: Callable[..., MappedInvoice]) -> None:
    row = map_("EUR", "2022-11-02", _rate("11.32", "2024-03-15") | _rate("10.75", "2022-11-02")).invoice
    assert (row["exchange_rate"], row["total_sek"]) == (Decimal("10.75"), Decimal("13437.5"))

  def test_a_eur_invoice_with_no_obtainable_rate_is_reported(self, map_: Callable[..., MappedInvoice]) -> None:
    mapped = map_("EUR", rates={})
    assert [mapped.invoice[column] for column in ("exchange_rate", "subtotal_sek", "vat_amount_sek", "total_sek")] == [None] * 4
    assert mapped.fx_unresolved == FxUnresolved("EUR", "2024-03-15", "rate_unavailable")

  def test_a_currency_with_no_rate_source_is_reported_as_unsupported(self, map_: Callable[..., MappedInvoice]) -> None:
    mapped = map_("JPY", rates={})
    assert (mapped.invoice["exchange_rate"], mapped.invoice["total_sek"]) == (None, None)
    assert mapped.fx_unresolved == FxUnresolved("JPY", "2024-03-15", "unsupported_currency")

  def test_never_converts_a_foreign_invoice_when_no_index_is_supplied(self, map_: Callable[..., MappedInvoice]) -> None:
    mapped = map_("EUR")
    assert (mapped.invoice["exchange_rate"], mapped.invoice["total_sek"]) == (None, None)
    assert mapped.fx_unresolved is not None
    assert mapped.fx_unresolved.reason == "rate_unavailable"
