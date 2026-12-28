"""Port of src/lib/forecast/__tests__/realise.test.ts: an arriving bank row that pays an open forecast row realises it, by Arkiv's rule
(same amount to the öre, SEK, within ten days, the right sign; a name proves it, one amount hit is taken alone, two are nobody's). The pure
pairing runs on its own; the loader runs over real rows where the TS queued a mock."""

from typing import Any
from uuid import uuid4

import pytest
from api.reports import forecast_realise
from api.reports.forecast_realise import pick_realisations, realise_forecast_rows
from api.tests.reports.conftest import Books
from sqlalchemy import text


def row(**over: Any) -> dict[str, Any]:
  stated = {"id": "row-1", "expected_date": "2026-11-20", "amount": 48000, "direction": "in", "currency": "SEK", "note": None, "external_source": None}
  return {**stated, **over}


def bank(**over: Any) -> dict[str, Any]:
  texts = {"description": "INSATTNING", "original_description": None, "merchant_name": None}
  return {"id": "tx-1", "date": "2026-11-18", "amount": 48000, "currency": "SEK", **texts, "is_ignored": False, **over}


class TestPickRealisations:
  def test_takes_the_only_bank_row_with_the_amount_within_the_tolerance_as_a_guess(self) -> None:
    assert pick_realisations([row()], [bank()]) == [("row-1", "tx-1", "guessed")]

  def test_is_proven_when_the_bank_text_names_the_rows_note(self) -> None:
    rent = row(direction="out", amount=18750, note="Kvarnen")
    assert pick_realisations([rent], [bank(amount=-18750, description="KVARNEN FASTIGHETS AB")]) == [("row-1", "tx-1", "proven")]

  def test_lets_a_name_decide_between_two_bank_rows_of_the_same_amount(self) -> None:
    arrived = [bank(id="tx-a", description="SWISH OKAND"), bank(id="tx-b", description="BOOM PAYOUT")]
    assert pick_realisations([row(note="Boom")], arrived) == [("row-1", "tx-b", "proven")]
    assert pick_realisations([row(external_source="boom")], arrived) == [("row-1", "tx-b", "proven")]

  def test_takes_nothing_when_two_bank_rows_fit_and_neither_is_named(self) -> None:
    assert pick_realisations([row()], [bank(id="tx-a"), bank(id="tx-b")]) == []

  def test_needs_the_amount_to_the_ore_the_right_sign_sek_and_the_date_within_ten_days(self) -> None:
    for wrong in ({"amount": 48000.01}, {"amount": -48000}, {"currency": "EUR"}, {"date": "2026-11-09"}, {"date": "2026-12-01"}):
      assert pick_realisations([row()], [bank(**wrong)]) == []
    assert pick_realisations([row(direction="out")], [bank(amount=48000)]) == []
    # Ten days either side is inside, and a bank row without a currency is SEK.
    for right in ({"date": "2026-11-10"}, {"date": "2026-11-30"}, {"currency": None}):
      assert len(pick_realisations([row()], [bank(**right)])) == 1

  def test_reads_a_numeric_string_amount_as_the_database_sends_it(self) -> None:
    assert len(pick_realisations([row(amount="48000.00")], [bank(amount="48000.00")])) == 1

  def test_never_uses_an_ignored_bank_row_or_one_that_realised_a_row_already(self) -> None:
    assert pick_realisations([row()], [bank(is_ignored=True)]) == []
    assert pick_realisations([row()], [bank()], {"tx-1"}) == []

  def test_gives_one_bank_row_to_one_forecast_row_the_earliest_first(self) -> None:
    rows = [row(id="row-late", expected_date="2026-11-24"), row(id="row-early", expected_date="2026-11-16")]
    assert pick_realisations(rows, [bank()]) == [("row-early", "tx-1", "guessed")]

  def test_pairs_each_of_two_rows_with_its_own_bank_row(self) -> None:
    rows = [row(id="rent", direction="out", amount=18750, expected_date="2026-11-01"), row(id="booking", amount=9200)]
    arrived = [bank(id="tx-rent", amount=-18750, date="2026-10-31"), bank(id="tx-booking", amount=9200)]
    assert pick_realisations(rows, arrived) == [("rent", "tx-rent", "guessed"), ("booking", "tx-booking", "guessed")]


@pytest.mark.asyncio
class TestRealiseForecastRows:
  async def expected(self, books: Books, day: str = "2026-11-20", **columns: Any) -> str:
    stated = {"amount": 48000, "direction": "in", "category": "revenue", "source": "manual", "status": "open", "confidence": "likely", "currency": "SEK"}
    return await books.insert("cash_forecast_rows", **{**stated, "expected_date": day, **columns})

  async def arrived(self, books: Books, **over: Any) -> dict[str, Any]:
    """A bank row in the books, as the transaction.synced event carries it."""
    stated = bank(**over)
    columns = {key: stated[key] for key in ("date", "amount", "currency", "description")}
    return {**stated, "id": await books.insert("transactions", **columns)}

  async def stored(self, books: Books) -> dict[str, tuple[str, str | None]]:
    rows = await books.session.execute(text("SELECT id, status, matched_transaction_id FROM cash_forecast_rows WHERE company_id = :c"), {"c": books.company_id})
    return {str(r.id): (r.status, str(r.matched_transaction_id) if r.matched_transaction_id else None) for r in rows}

  async def test_reads_open_unlinked_rows_around_the_arrivals_and_marks_the_paid_one_realised(self, books: Books) -> None:
    paid = await self.expected(books)
    # Ten days either way of the arrival on 2026-11-18, and no further.
    edges = [await self.expected(books, day, amount=1) for day in ("2026-11-08", "2026-11-28")]
    left_out = [
      await self.expected(books, "2026-11-07", amount=1),
      await self.expected(books, "2026-11-29", amount=1),
      await self.expected(books, "2026-11-17", invoice_id=str(uuid4())),
      await self.expected(books, "2026-11-17", supplier_invoice_id=str(uuid4())),
    ]
    cancelled = await self.expected(books, "2026-11-17", status="cancelled")
    other = Books(books.session, uuid4(), books.user_id, books.period_id)
    await self.expected(other, "2026-11-17")
    tx = await self.arrived(books)

    assert await realise_forecast_rows(books.session, str(books.company_id), [tx]) == {"checked": 3, "realised": 1}
    assert await self.stored(books) == {
      paid: ("realised", tx["id"]),
      cancelled: ("cancelled", None),
      **dict.fromkeys([*edges, *left_out], ("open", None)),
    }

  async def test_does_not_count_a_row_another_writer_closed_first(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    closed = await self.expected(books)

    async def cancelled_meanwhile(*_: Any) -> set[str]:
      await books.session.execute(text("UPDATE cash_forecast_rows SET status = 'cancelled' WHERE id = :id"), {"id": closed})
      return set()

    monkeypatch.setattr(forecast_realise._RealiseRepository, "already_used", cancelled_meanwhile)
    assert await realise_forecast_rows(books.session, books.company_id, [await self.arrived(books)]) == {"checked": 1, "realised": 0}
    assert await self.stored(books) == {closed: ("cancelled", None)}

  async def test_leaves_a_bank_row_alone_that_realised_a_row_on_an_earlier_delivery(self, books: Books) -> None:
    tx = await self.arrived(books)
    await self.expected(books, "2026-11-16", status="realised", matched_transaction_id=tx["id"])
    second = await self.expected(books)
    assert await realise_forecast_rows(books.session, books.company_id, [tx]) == {"checked": 1, "realised": 0}
    assert (await self.stored(books))[second] == ("open", None)

  async def test_reads_nothing_for_an_arrival_of_ignored_rows_only(self) -> None:
    no_database: Any = None
    assert await realise_forecast_rows(no_database, str(uuid4()), [bank(is_ignored=True)]) == {"checked": 0, "realised": 0}

  async def test_raises_on_a_failed_write_so_an_outbox_delivery_is_retried(self, books: Books) -> None:
    open_row = await self.expected(books)
    # The bank row is gone: the database refuses the reference.
    with pytest.raises(RuntimeError, match="forecast row update failed: "):
      await realise_forecast_rows(books.session, books.company_id, [bank(id=str(uuid4()))])
    assert await self.stored(books) == {open_row: ("open", None)}
