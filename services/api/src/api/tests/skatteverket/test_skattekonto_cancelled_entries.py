"""Port of src/lib/skatteverket/__tests__/skattekonto-cancelled-entries.test.ts."""

from typing import Any

import pytest
from api.skatteverket.skattekonto_cancelled_entries import find_cancelled_entry_ids, find_imported_storno_pairs, load_cancelled_entry_ids
from api.tests.skatteverket.matching import LedgerLine, Matching

DAY = "2026-07-13"
AVGIFT: tuple[LedgerLine, ...] = (("1630", 0, 7704), ("2940", 7704, 0))
AVGIFT_BACK: tuple[LedgerLine, ...] = (("1630", 7704, 0), ("2940", 0, 7704))


def entry(id_: str, voucher: int, date: str, *lines: LedgerLine, **extra: Any) -> dict[str, Any]:
  return {
    "id": id_,
    "entry_date": date,
    "status": "posted",
    "voucher_series": "A",
    "voucher_number": voucher,
    "description": f"Verifikat {voucher}",
    "lines": [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in lines],
  } | extra


class TestFindCancelledEntryIds:
  def test_an_imported_storno_pair_on_one_date(self) -> None:
    """crm#128"""
    original, storno = entry("a177", 177, DAY, *AVGIFT), entry("a178", 178, DAY, *AVGIFT_BACK)
    real = entry("a157", 157, DAY, ("1630", 0, 12225), ("2710", 4521, 0), ("2731", 7704, 0))
    assert find_cancelled_entry_ids([real, storno, original]) == {"a177", "a178"}

  def test_a_later_correction_that_names_the_original_voucher(self) -> None:
    original = entry("a177", 177, DAY, *AVGIFT)
    correction = entry("a190", 190, "2026-07-30", *AVGIFT_BACK, description="Korrigering av ver.nr. A177, Arbetsgivaravgift")
    assert find_cancelled_entry_ids([original, correction]) == {"a177", "a190"}

  def test_not_a_payment_and_a_later_refund_of_the_same_amount(self) -> None:
    payment = entry("p", 10, "2026-03-01", ("1630", 5000, 0), ("1930", 0, 5000))
    refund = entry("r", 20, "2026-03-20", ("1630", 0, 5000), ("1930", 5000, 0), description="Utbetalning från skattekontot")
    assert find_cancelled_entry_ids([payment, refund]) == set()

  def test_a_number_that_is_only_a_prefix_of_another_is_no_reference(self) -> None:
    original = entry("a17", 17, "2026-03-01", ("1630", 0, 100), ("2940", 100, 0))
    other = entry("x", 30, "2026-03-05", ("1630", 100, 0), ("2940", 0, 100), description="Se A170")
    assert find_cancelled_entry_ids([original, other]) == set()

  def test_an_in_app_storno_by_its_markers_and_pairs_one_to_one(self) -> None:
    reversed_ = entry("orig", 1, "2026-01-10", ("1630", 0, 300), ("2710", 300, 0), status="reversed", reversed_by_id="st")
    storno = entry("st", 2, "2026-01-20", ("1630", 300, 0), ("2710", 0, 300), reverses_id="orig")
    twin_a = entry("t1", 3, "2026-02-12", ("1630", 0, 900), ("2731", 900, 0))
    twin_b = entry("t2", 4, "2026-02-12", ("1630", 0, 900), ("2731", 900, 0))
    twin_storno = entry("t3", 5, "2026-02-12", ("1630", 900, 0), ("2731", 0, 900))
    cancelled = find_cancelled_entry_ids([reversed_, storno, twin_a, twin_b, twin_storno])
    assert cancelled >= {"orig", "st", "t3"}
    # Two identical bookings, one storno: exactly one of them is cancelled.
    assert len(cancelled & {"t1", "t2"}) == 1


class TestFindImportedStornoPairs:
  def test_the_imported_pairs_only_earlier_first(self) -> None:
    date = "2025-08-19"
    original = entry("v290", 290, date, ("1630", 0, 65484), ("2650", 65484, 0))
    annulment = entry("v463", 463, date, ("1630", 65484, 0), ("2650", 0, 65484), description="Annullering av A290: Momsdebitering - Skatteverket")
    reversed_ = entry("orig", 1, date, ("1630", 0, 300), ("2710", 300, 0), status="reversed", reversed_by_id="st")
    storno = entry("st", 2, date, ("1630", 300, 0), ("2710", 0, 300), reverses_id="orig")
    assert find_imported_storno_pairs([annulment, storno, original, reversed_]) == [("v290", "v463")]


@pytest.mark.asyncio
class TestLoadCancelledEntryIds:
  async def load(self, matching: Matching) -> set[str]:
    found = await load_cancelled_entry_ids(matching.session, matching.company_id, "2026-06-29", "2026-07-27", "1630")
    return {matching.names[id_] for id_ in found}

  async def test_reads_the_entries_on_the_account_around_the_window_with_all_their_lines(self, matching: Matching) -> None:
    await matching.entry("a177", *AVGIFT, on=DAY)
    await matching.entry("a178", *AVGIFT_BACK, on=DAY)
    # Opposite on 1630 alone: the other line says it is another event.
    await matching.entry("moms", ("1630", 7704, 0), ("2650", 0, 7704), on=DAY)
    assert await self.load(matching) == {"a177", "a178"}

  async def test_looks_31_days_past_the_window_on_either_side(self, matching: Matching) -> None:
    for first, last in (("2026-05-29", "2026-08-27"), ("2026-05-28", "2026-08-28")):
      for day, amount in ((first, 100), (last, 200)):
        await matching.entry(f"{day} booked", ("1630", 0, amount), ("2940", amount, 0), on=day)
        await matching.entry(f"{day} storno", ("1630", amount, 0), ("2940", 0, amount), on=day)
    assert await self.load(matching) == {"2026-05-29 booked", "2026-05-29 storno", "2026-08-27 booked", "2026-08-27 storno"}
