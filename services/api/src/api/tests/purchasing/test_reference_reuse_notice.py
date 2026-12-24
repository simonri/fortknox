"""Port of src/lib/supplier-invoices/__tests__/reference-reuse-notice.test.ts: what a registration made without the editor
is told about its payment reference, the two cases the editor asks a person about in the editor's own sentence, and nothing
for a routine reuse. The lookup is replaced, as the TS replaced it; its rules are test_duplicate_lookup_lib.py's."""

from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from api.common.format import format_currency
from api.supplier_invoices import duplicate_lookup
from api.supplier_invoices.reference_reuse_notice import reference_reuse_notice

pytestmark = pytest.mark.asyncio

SESSION = cast(Any, object())
EARLIER: dict[str, Any] = {
  "id": "si-1",
  "supplier_invoice_number": "1001",
  "arrival_number": 40,
  "invoice_date": "2026-10-01",
  "total": 1250,
  "currency": "SEK",
  "ore_rounding": None,
  "status": "paid",
  "voucher": {"journal_entry_id": "je-1", "label": "A71"},
  "payment": {"state": "paid", "paid_at": "2026-10-28"},
}
GIVEN: dict[str, Any] = {
  "supplier_id": "sup-1",
  "number": "1002",
  "reference": "7350 0123 4567",
  "invoice_date": "2026-11-01",
  "total": 1250,
  "currency": "SEK",
}


@pytest.fixture
def lookup(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  mock = AsyncMock(return_value=answer(None))
  monkeypatch.setattr(duplicate_lookup, "lookup_supplier_invoice_duplicates", mock)
  return mock


def answer(reference: dict[str, Any] | None) -> dict[str, Any]:
  return {"number": None, "reference": reference}


async def notice(log: Any = None, **overrides: Any) -> Any:
  return await reference_reuse_notice(SESSION, "c-1", **{**GIVEN, **overrides}, log=log or Mock())


async def test_names_the_one_other_invoice_with_the_reference_in_the_editors_words_and_says_it_is_paid(lookup: AsyncMock) -> None:
  lookup.return_value = answer({"invoice": EARLIER, "count": 1, "twin": None, "needs_acknowledgement": True})
  found = await notice()
  lookup.assert_awaited_once_with(SESSION, "c-1", **GIVEN, exclude_invoice_id=None)
  assert found["reused"] == {"invoice": EARLIER, "count": 1, "twin": False}
  amount = format_currency(1250, "SEK")
  assert found["message_sv"] == f"Referensen används redan på faktura 1001 (2026-10-01, {amount}), verifikat A71. Den är betald 2026-10-28."
  assert found["message_en"] == f"The reference is already on invoice 1001 (2026-10-01, {amount}), verifikat A71. It was paid on 2026-10-28."


async def test_names_a_twin_by_its_ankomstnummer_when_it_has_no_number_whatever_the_count(lookup: AsyncMock) -> None:
  twin = {**EARLIER, "id": "si-2", "supplier_invoice_number": None, "arrival_number": 7, "voucher": None, "payment": {"state": "unpaid"}}
  lookup.return_value = answer({"invoice": EARLIER, "count": 4, "twin": twin, "needs_acknowledgement": True})
  found = await notice()
  assert found["reused"] == {"invoice": twin, "count": 4, "twin": True}
  assert found["message_sv"] == "Samma referens, datum och belopp finns redan på fakturan med ankomstnummer 7. Den är inte betald."
  assert found["message_en"] == "The same reference, date and amount are already on the invoice with arrival number 7. It is not paid."


async def test_says_nothing_when_the_reference_is_routine_when_no_other_invoice_carries_it_or_when_there_is_none(lookup: AsyncMock) -> None:
  lookup.return_value = answer({"invoice": EARLIER, "count": 3, "twin": None, "needs_acknowledgement": False})
  assert await notice() is None
  lookup.return_value = answer(None)
  assert await notice() is None
  assert lookup.await_count == 2
  assert await notice(reference=None) is None
  assert lookup.await_count == 2


async def test_asks_with_the_amount_to_pay_and_nothing_about_a_persons_utlagg(lookup: AsyncMock) -> None:
  await notice(total=1234.56, ore_rounding=True)
  assert lookup.await_args is not None
  assert float(lookup.await_args.kwargs["total"]) == 1235
  await notice(total=1234.56)
  assert float(lookup.await_args.kwargs["total"]) == 1234.56
  assert lookup.await_count == 2
  assert await notice(total=1234.56, paid_privately=True) is None
  assert lookup.await_count == 2


async def test_says_nothing_when_the_lookup_fails_and_logs_it(lookup: AsyncMock) -> None:
  lookup.side_effect = RuntimeError("read failed")
  log = Mock()
  assert await notice(log) is None
  log.warning.assert_called_once()
