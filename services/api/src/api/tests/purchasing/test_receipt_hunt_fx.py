"""Port of src/lib/receipt-hunt/__tests__/fx.test.ts (purchasing.api.04) over api.expenses.receipt_hunt.fx.

Putting a foreign receipt into kronor. What matters is that it only ever adds a number nobody had, never removes a
pair the hunt could already make, and never invents a rate it could not fetch. Riksbanken's fetchExchangeRate and
convertToSEK are mocked as the TS mocked them."""

from typing import Any

import pytest
from api.currency import riksbanken
from api.expenses.receipt_hunt.fx import attach_sek_totals
from api.money import round_ore_double

pytestmark = pytest.mark.asyncio


class FakeRates:
  def __init__(self) -> None:
    self.answer: Any = {"currency": "EUR", "rate": 11.19, "date": "2026-06-15"}
    self.calls: list[tuple[Any, ...]] = []

  async def __call__(self, *args: Any) -> Any:
    self.calls.append(args)
    if isinstance(self.answer, BaseException):
      raise self.answer
    return self.answer


@pytest.fixture
def rates(monkeypatch: pytest.MonkeyPatch) -> FakeRates:
  fake = FakeRates()
  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fake)
  monkeypatch.setattr(riksbanken, "convert_to_sek", lambda amount, rate: amount * rate)
  return fake


def item(currency: str, total: float | None, date: str | None = "2026-06-15", id_: str = "i1") -> dict[str, Any]:
  return {
    "id": id_,
    "document_id": f"d-{id_}",
    "channel_context": None,
    "extracted_data": {"supplier": {"name": "Anthropic, PBC"}, "invoice": {"currency": currency, "invoiceDate": date}, "totals": {"total": total}},
  }


async def test_resolves_a_foreign_total_into_kronor(rates: FakeRates) -> None:
  # Anthropic bills 180 EUR; the statement reads -2 014,32 kr. Neither number appears in the other document.
  [out] = await attach_sek_totals(None, [item("EUR", 180)])  # type: ignore[arg-type]
  assert out["sek_total"] == 2014.2


async def test_rounds_to_ore_rather_than_carrying_a_float_into_a_comparison(rates: FakeRates) -> None:
  rates.answer = {"currency": "USD", "rate": 9.747, "date": "2026-06-19"}
  [out] = await attach_sek_totals(None, [item("USD", 104.23)])  # type: ignore[arg-type]
  assert out["sek_total"] == round_ore_double(104.23 * 9.747)


async def test_leaves_a_swedish_receipt_alone(rates: FakeRates) -> None:
  [out] = await attach_sek_totals(None, [item("SEK", 425)])  # type: ignore[arg-type]
  assert "sek_total" not in out
  assert rates.calls == []


async def test_asks_for_a_rate_once_per_currency_and_day_not_once_per_receipt(rates: FakeRates) -> None:
  # Riksbanken answers 429 to a caller that asks per document, and a run holds a dozen receipts from the same vendor.
  await attach_sek_totals(None, [item("EUR", 180, "2026-06-15", "a"), item("EUR", 225, "2026-06-15", "b"), item("EUR", 22.5, "2026-06-15", "c")])  # type: ignore[arg-type]
  assert len(rates.calls) == 1


async def test_still_asks_again_for_another_day(rates: FakeRates) -> None:
  await attach_sek_totals(None, [item("EUR", 180, "2026-06-15", "a"), item("EUR", 180, "2026-07-15", "b")])  # type: ignore[arg-type]
  assert len(rates.calls) == 2


async def test_leaves_the_receipt_untouched_when_no_rate_can_be_had(rates: FakeRates) -> None:
  # Exactly as incomparable as before, which is the point: the hunt loses nothing it previously had.
  rates.answer = None
  [out] = await attach_sek_totals(None, [item("EUR", 180)])  # type: ignore[arg-type]
  assert "sek_total" not in out


async def test_survives_the_rate_service_failing_outright(rates: FakeRates) -> None:
  rates.answer = RuntimeError("riksbanken 429")
  [out] = await attach_sek_totals(None, [item("EUR", 180)])  # type: ignore[arg-type]
  assert "sek_total" not in out


async def test_does_not_guess_at_a_currency_riksbanken_has_no_series_for(rates: FakeRates) -> None:
  [out] = await attach_sek_totals(None, [item("ZWL", 500)])  # type: ignore[arg-type]
  assert "sek_total" not in out
  assert rates.calls == []


async def test_refuses_to_date_an_undated_receipt_with_today(rates: FakeRates) -> None:
  # Today's rate on a receipt of unknown age would make something incomparable look comparable.
  [out] = await attach_sek_totals(None, [item("EUR", 180, None)])  # type: ignore[arg-type]
  assert "sek_total" not in out


async def test_ignores_a_receipt_with_no_total_to_convert(rates: FakeRates) -> None:
  [out] = await attach_sek_totals(None, [item("EUR", None)])  # type: ignore[arg-type]
  assert "sek_total" not in out
  assert rates.calls == []
