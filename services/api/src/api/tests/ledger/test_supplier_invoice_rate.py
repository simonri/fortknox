"""src/lib/currency/__tests__/supplier-invoice-rate.test.ts: the exchange-rate resolver every supplier-invoice create
path shares, and the SEK columns it yields. fetch_exchange_rate is replaced on api.currency.riksbanken, the attribute
the resolver reads, as the TS mocked the module export."""

from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import httpx
import pytest
import pytest_asyncio
from api.common import fetch as fetch_module
from api.currency import riksbanken
from api.currency.supplier_invoice_rate import resolve_supplier_invoice_exchange_rate, supplier_invoice_sek_amounts

D = Decimal
REAL_FETCH_EXCHANGE_RATE = riksbanken.fetch_exchange_rate
# The resolver only hands the session through to fetch_exchange_rate, so a sentinel proves it was passed (that is what
# turns the shared exchange_rates table into a read-through cache).
SESSION: Any = object()


class FetchSpy:
  def __init__(self) -> None:
    self.calls: list[tuple[Any, ...]] = []
    self.result: Any = None
    self.raises: BaseException | None = None

  async def __call__(self, *args: Any) -> Any:
    self.calls.append(args)
    if self.raises is not None:
      raise self.raises
    return self.result


@pytest.fixture
def fetch(monkeypatch: pytest.MonkeyPatch) -> FetchSpy:
  spy = FetchSpy()
  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", spy)
  return spy


@pytest_asyncio.fixture
async def riksbanken_refused(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
  """The real module, behind the replaced fetch_exchange_rate: it holds the cool-off the resolver asks about."""
  riksbanken.reset_exchange_rate_state_for_tests()

  async def network_error(url: str, init: Any = None) -> Any:
    raise httpx.ConnectError("Network error")

  with monkeypatch.context() as patch:
    patch.setattr(fetch_module, "fetch", network_error)
    await REAL_FETCH_EXCHANGE_RATE("EUR", "2026-03-02")
  yield
  riksbanken.reset_exchange_rate_state_for_tests()


@pytest.mark.asyncio
class TestResolveSupplierInvoiceExchangeRate:
  async def test_treats_an_omitted_currency_as_sek_at_rate_1_with_no_stored_exchange_rate(self, fetch: FetchSpy) -> None:
    result = await resolve_supplier_invoice_exchange_rate(SESSION, invoice_date="2026-03-02")
    assert result.ok is True
    assert result.rate == {"currency": "SEK", "rate": 1, "exchangeRate": None, "exchangeRateDate": None, "source": "sek"}
    assert fetch.calls == []

  async def test_ignores_a_rate_supplied_alongside_sek(self, fetch: FetchSpy) -> None:
    result = await resolve_supplier_invoice_exchange_rate(SESSION, currency="SEK", invoice_date="2026-03-02", supplied_rate=D("11.5"))
    assert result.ok is True
    assert result.rate is not None
    assert result.rate["rate"] == 1
    assert result.rate["exchangeRate"] is None

  async def test_trusts_a_positive_caller_supplied_rate_on_a_foreign_invoice(self, fetch: FetchSpy) -> None:
    result = await resolve_supplier_invoice_exchange_rate(SESSION, currency="EUR", invoice_date="2026-03-02", supplied_rate=D("11.37"))
    assert result.ok is True
    assert result.rate is not None
    assert result.rate["rate"] == D("11.37")
    assert result.rate["exchangeRate"] == D("11.37")
    # A hand-entered rate's source cannot be vouched for, so no observation date is claimed.
    assert result.rate["exchangeRateDate"] is None
    assert result.rate["source"] == "supplied"
    assert fetch.calls == []

  async def test_fetches_for_the_invoice_date_passing_the_session(self, fetch: FetchSpy) -> None:
    fetch.result = {"currency": "USD", "rate": D("10.4"), "date": "2026-02-27"}
    result = await resolve_supplier_invoice_exchange_rate(SESSION, currency="USD", invoice_date="2026-03-02")
    assert result.ok is True
    assert result.rate is not None
    assert result.rate["rate"] == D("10.4")
    assert result.rate["exchangeRateDate"] == "2026-02-27"
    assert result.rate["source"] == "fetched"
    ((currency_arg, day_arg, session_arg),) = fetch.calls
    assert currency_arg == "USD"
    assert day_arg == "2026-03-02"
    assert session_arg is SESSION

  async def test_refuses_when_riksbanken_yields_nothing_rather_than_guessing_a_rate(self, fetch: FetchSpy) -> None:
    fetch.result = None
    result = await resolve_supplier_invoice_exchange_rate(SESSION, currency="GBP", invoice_date="2026-03-02")
    assert (result.ok, result.currency, result.invoiceDate, result.rate) == (False, "GBP", "2026-03-02", None)

  async def test_refuses_when_the_fetch_throws_instead_of_returning_null(self, fetch: FetchSpy) -> None:
    fetch.raises = RuntimeError("boom")
    result = await resolve_supplier_invoice_exchange_rate(SESSION, currency="NOK", invoice_date="2026-03-02")
    assert result.ok is False

  async def test_refuses_a_currency_with_no_riksbanken_series_instead_of_storing_it_unconverted(self, fetch: FetchSpy) -> None:
    result = await resolve_supplier_invoice_exchange_rate(SESSION, currency="JPY", invoice_date="2026-03-02")
    assert result.ok is False
    assert fetch.calls == []

  async def test_falls_back_to_a_supplied_rate_for_an_unsupported_currency(self, fetch: FetchSpy) -> None:
    result = await resolve_supplier_invoice_exchange_rate(SESSION, currency="JPY", invoice_date="2026-03-02", supplied_rate=D("0.072"))
    assert result.ok is True
    assert result.rate is not None
    assert result.rate["rate"] == D("0.072")

  async def test_refuses_an_implausibly_large_supplied_rate_instead_of_storing_it(self, fetch: FetchSpy) -> None:
    # Same bound as the match_batch_allocate RPC (0 < rate < 100000); refused, not silently replaced by a fetch.
    result = await resolve_supplier_invoice_exchange_rate(SESSION, currency="EUR", invoice_date="2026-03-02", supplied_rate=100000)
    assert (result.ok, result.currency, result.invoiceDate) == (False, "EUR", "2026-03-02")
    assert fetch.calls == []

  async def test_when_riksbanken_has_just_refused_a_request_marks_a_failed_fetch_temporary(self, fetch: FetchSpy, riksbanken_refused: None) -> None:
    # A staged invoice is then handed back and not consumed.
    fetch.result = None
    result = await resolve_supplier_invoice_exchange_rate(SESSION, currency="EUR", invoice_date="2026-03-02")
    assert (result.ok, result.currency, result.invoiceDate, result.temporary) == (False, "EUR", "2026-03-02", True)

  async def test_when_riksbanken_has_just_refused_a_request_does_not_mark_a_refused_supplied_rate_temporary(
    self, fetch: FetchSpy, riksbanken_refused: None
  ) -> None:
    # Waiting will not fix it.
    result = await resolve_supplier_invoice_exchange_rate(SESSION, currency="EUR", invoice_date="2026-03-02", supplied_rate=100000)
    assert (result.ok, result.currency, result.invoiceDate, result.temporary) == (False, "EUR", "2026-03-02", None)

  async def test_still_trusts_a_large_supplied_rate_just_below_the_plausibility_bound(self, fetch: FetchSpy) -> None:
    result = await resolve_supplier_invoice_exchange_rate(SESSION, currency="EUR", invoice_date="2026-03-02", supplied_rate=D("99999.9999"))
    assert result.ok is True
    assert result.rate is not None
    assert result.rate["rate"] == D("99999.9999")
    assert result.rate["source"] == "supplied"
    assert fetch.calls == []

  async def test_rejects_a_non_positive_supplied_rate_and_falls_through_to_the_fetch(self, fetch: FetchSpy) -> None:
    fetch.result = {"currency": "EUR", "rate": D("11.1"), "date": "2026-03-02"}
    result = await resolve_supplier_invoice_exchange_rate(SESSION, currency="EUR", invoice_date="2026-03-02", supplied_rate=0)
    assert result.ok is True
    assert result.rate is not None
    assert result.rate["rate"] == D("11.1")
    assert result.rate["source"] == "fetched"

  async def test_refuses_a_malformed_invoice_date_without_calling_out_to_riksbanken(self, fetch: FetchSpy) -> None:
    result = await resolve_supplier_invoice_exchange_rate(SESSION, currency="EUR", invoice_date="not-a-date")
    assert result.ok is False
    assert fetch.calls == []


SEK_RATE: Any = {"currency": "SEK", "rate": 1, "exchangeRate": None, "exchangeRateDate": None, "source": "sek"}


class TestSupplierInvoiceSekAmounts:
  def test_mirrors_the_invoice_amounts_for_a_sek_invoice(self) -> None:
    assert supplier_invoice_sek_amounts(SEK_RATE, subtotal=1000, vat_amount=250, total=1250) == {"subtotal_sek": 1000, "vat_amount_sek": 250, "total_sek": 1250}

  def test_translates_every_column_at_the_same_rate(self) -> None:
    rate: Any = {"currency": "EUR", "rate": D("11.5"), "exchangeRate": D("11.5"), "exchangeRateDate": "2026-03-02", "source": "fetched"}
    assert supplier_invoice_sek_amounts(rate, subtotal=1000, vat_amount=250, total=1250) == {"subtotal_sek": 11500, "vat_amount_sek": 2875, "total_sek": 14375}

  def test_rounds_to_ore_with_round_ore_not_the_naive_half_value_form(self) -> None:
    # 0.1 * 10.05 = 1.0049999999999999 in IEEE-754; the naive Math.round(x*100)/100 drops it to 1.00.
    rate: Any = {"currency": "USD", "rate": D("10.05"), "exchangeRate": D("10.05"), "exchangeRateDate": None, "source": "supplied"}
    result = supplier_invoice_sek_amounts(rate, subtotal=D("0.1"), vat_amount=D("0.1"), total=D("0.2"))
    assert result["subtotal_sek"] == D("1.01")
    assert result["total_sek"] == D("2.01")
