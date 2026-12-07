"""Where a company's own invoice series stands (src/lib/company/__tests__/invoice-number-series.test.ts)."""

from typing import Any

import pytest
from api.companies.invoice_number_series import format_series_number, invoice_series_behind_messages, read_invoice_series, series_number_of
from api.invoices import numbering


class TestSeriesNumberOf:
  def test_reads_bare_digits_and_digits_after_the_company_prefix(self) -> None:
    assert series_number_of("70", None) == 70
    assert series_number_of("0070", "") == 70
    assert series_number_of("F-0123", "F-") == 123

  def test_under_a_prefixed_series_counts_only_prefixed_numbers(self) -> None:
    assert series_number_of("123", "F-") is None
    assert series_number_of("535883", "A") is None
    assert series_number_of("A535", "A") == 535

  def test_leaves_numbers_outside_the_series_alone(self) -> None:
    assert series_number_of("KR-1042", "") is None
    assert series_number_of("2025-001", None) is None
    assert series_number_of("PF-004", "F-") is None
    assert series_number_of("F-12A", "F-") is None
    assert series_number_of("", None) is None
    assert series_number_of(None, None) is None
    assert series_number_of("0", None) is None
    assert series_number_of("99999999999", None) is None


class TestFormatSeriesNumber:
  def test_prints_a_value_the_way_generate_invoice_number_does(self) -> None:
    assert format_series_number("", 7) == "007"
    assert format_series_number("F-", 668) == "F-668"
    assert format_series_number("PF-", 1) == "PF-001"
    assert format_series_number("", 114647) == "114647"


class TestInvoiceSeriesBehindMessages:
  def test_names_the_highest_number_and_the_next_one_to_set_in_both_languages(self) -> None:
    messages = invoice_series_behind_messages({"prefix": "", "highest_number": 668, "first_allowed": 669})
    assert "upp till 668" in messages["sv"]
    assert "Nästa fakturanummer på 669 eller högre" in messages["sv"]
    assert "Inställningar > Fakturor" in messages["sv"]
    assert "next_invoice_number to 669 or higher" in messages["en"]

  def test_prints_the_highest_number_with_the_series_prefix(self) -> None:
    messages = invoice_series_behind_messages({"prefix": "F-", "highest_number": 42, "first_allowed": 43})
    assert "upp till F-042" in messages["sv"]


class Rpc:
  def __init__(self, data: Any = None, error: BaseException | None = None) -> None:
    self.data, self.error = data, error
    self.calls: list[tuple[Any, ...]] = []

  async def __call__(self, session: Any, company_id: Any, document_type: str = "invoice", prefix: str | None = None, next_number: int | None = None) -> Any:
    self.calls.append((company_id, document_type, prefix, next_number))
    if self.error is not None:
      raise self.error
    return self.data


@pytest.mark.asyncio
class TestReadInvoiceSeries:
  async def test_asks_invoice_number_series_status_for_the_stored_setting_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
    state = {"prefix": "", "next_invoice_number": 667, "next_number": "669", "highest_number": 668, "behind": False, "first_allowed": 669}
    rpc = Rpc(state)
    monkeypatch.setattr(numbering, "invoice_number_series_status", rpc)
    assert await read_invoice_series(None, "company-1") == state  # type: ignore[arg-type]
    assert rpc.calls == [("company-1", "invoice", None, None)]

  async def test_passes_a_proposed_prefix_and_next_number_through_for_the_settings_check(self, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = Rpc(None)
    monkeypatch.setattr(numbering, "invoice_number_series_status", rpc)
    assert await read_invoice_series(None, "company-1", prefix="", next_number=669) is None  # type: ignore[arg-type]
    assert rpc.calls == [("company-1", "invoice", "", 669)]

  async def test_raises_the_database_error_so_a_check_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
    error = RuntimeError("unauthorized")
    monkeypatch.setattr(numbering, "invoice_number_series_status", Rpc(error=error))
    with pytest.raises(RuntimeError) as raised:
      await read_invoice_series(None, "company-1")  # type: ignore[arg-type]
    assert raised.value is error
