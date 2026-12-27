"""Port of src/extensions/general/skatteverket/__tests__/skattekonto-buckets.test.ts."""

from typing import Any

from api.skatteverket.skattekonto_buckets import split_transactions

TODAY = "2026-05-15"


def row(row_id: str, status: str = "upcoming", *, due: str | None = None, dated: str = "2026-05-12", ignored: bool = False) -> dict[str, Any]:
  return {"id": row_id, "status": status, "forfallodatum": due, "transaktionsdatum": dated, "is_ignored": ignored}


def split(*rows: dict[str, Any]) -> dict[str, list[str]]:
  """The ids in each bucket that holds any."""
  buckets = split_transactions(rows, TODAY)
  assert set(buckets) == {"booked", "overdue", "upcoming", "ignored"}
  return {name: [r["id"] for r in held] for name, held in buckets.items() if held}


class TestSplitTransactions:
  def test_routes_booked_rows_to_booked_regardless_of_date(self) -> None:
    assert split(row("a", "booked"), row("b", "booked", dated="2026-06-01")) == {"booked": ["a", "b"]}

  def test_routes_upcoming_with_past_forfallodatum_to_overdue(self) -> None:
    assert split(row("a", due="2026-05-12")) == {"overdue": ["a"]}

  def test_routes_upcoming_with_future_forfallodatum_to_upcoming(self) -> None:
    assert split(row("a", due="2026-06-12")) == {"upcoming": ["a"]}

  def test_treats_today_as_upcoming_not_overdue(self) -> None:
    assert split(row("a", due=TODAY)) == {"upcoming": ["a"]}

  def test_falls_back_to_transaktionsdatum_when_forfallodatum_is_null(self) -> None:
    assert split(row("past", dated="2026-05-10"), row("future", dated="2026-05-20")) == {"overdue": ["past"], "upcoming": ["future"]}

  def test_handles_a_mixed_input(self) -> None:
    rows = [row("b1", "booked"), row("o1", due="2026-05-01"), row("u1", due="2026-05-31"), row("o2", due="2026-05-14")]
    assert split(*rows) == {"booked": ["b1"], "overdue": ["o1", "o2"], "upcoming": ["u1"]}

  def test_routes_ignored_rows_to_the_ignored_bucket_regardless_of_status(self) -> None:
    rows = [row("a", "booked", ignored=True), row("b", due="2026-05-01", ignored=True), row("c", "booked")]
    assert split(*rows) == {"ignored": ["a", "b"], "booked": ["c"]}
