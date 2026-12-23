"""Port of src/lib/reconciliation/__tests__/skattekonto-ledger-plan.test.ts (18 cases): which open Skatteverket rows
which open verifikat on 1630 hold."""

from dataclasses import replace
from decimal import Decimal

from api.reconciliation.skattekonto_ledger_plan import MAX_PLAN_ROWS_PER_ENTRY, LedgerPlanItem, PlannedLedgerLink, plan_skattekonto_ledger_links

plan = plan_skattekonto_ledger_links


def item(item_id: str, on: str, amount: Decimal | int | str, linkable: bool = True) -> LedgerPlanItem:
  return LedgerPlanItem(item_id, on, Decimal(amount), linkable)


r = v = item


def month(prefix: str, interest_date: str, draw_date: str, charges: list[int], interest: int) -> tuple[list[LedgerPlanItem], LedgerPlanItem]:
  """One month the way the previous system booked it (PH 171): the interest row a week before the draw, the charges on
  the draw day, and one verifikat on the draw day holding all of them."""
  rows = [r(f"{prefix}-i", interest_date, interest), *(r(f"{prefix}-{i}", draw_date, c) for i, c in enumerate(charges))]
  return rows, v(f"M-{prefix}", draw_date, sum(charges) + interest)


def shape(planned: list[PlannedLedgerLink]) -> list[tuple[str, list[str]]]:
  return [(p.journal_entry_id, p.event_ids) for p in planned]


class TestPlanSkattekontoLedgerLinks:
  def test_links_a_month_of_rows_to_the_one_verifikat_that_holds_them_interest_a_week_early_included(self) -> None:
    rows, entry = month("jul", "2025-07-05", "2025-07-14", [-33682, -25746, -9884], 91)
    assert plan(rows, [entry]) == [PlannedLedgerLink("M-jul", ["jul-i", "jul-0", "jul-1", "jul-2"], Decimal(-69221), "2025-07-05", "2025-07-14")]

  def test_splits_a_year_of_monthly_summaries_into_one_link_per_verifikat(self) -> None:
    months = [
      month("jul", "2025-07-05", "2025-07-14", [-33682, -25746, -9884], 91),
      month("aug", "2025-08-02", "2025-08-18", [-114824, -16841, -12873, -11393], 74),
      month("sep", "2025-09-06", "2025-09-12", [-11393, -227, -129], 94),
    ]
    planned = plan([row for rows, _ in months for row in rows], [entry for _, entry in months])
    assert [(p.journal_entry_id, len(p.event_ids)) for p in planned] == [("M-jul", 4), ("M-aug", 5), ("M-sep", 4)]

  def test_leaves_a_month_alone_whose_rows_do_not_add_up_and_still_links_the_months_after_it(self) -> None:
    april, april_entry = month("apr", "2026-04-04", "2026-04-13", [-34582, -27506, -11393], 62)
    may, may_entry = month("may", "2026-05-02", "2026-05-12", [-111582, -17291, -13753, -11393], 54)
    # The April preliminärskatt row is ignored: the verifikat holds 11 393 more than the open rows.
    planned = plan([row for row in april if row.id != "apr-2"] + may, [april_entry, may_entry])
    assert shape(planned) == [("M-may", ["may-i", "may-0", "may-1", "may-2", "may-3"])]

  def test_pairs_a_verifikat_with_rows_posted_weeks_later_around_the_months_linked_in_between(self) -> None:
    # Moms for Q2 booked on the period end, posted by Skatteverket on 12 August.
    july, july_entry = month("jul", "2025-07-05", "2025-07-14", [-33682, -25746], 91)
    planned = plan([*july, r("moms", "2025-08-12", -114824)], [v("M-moms", "2025-06-30", -114824), july_entry])
    assert shape(planned) == [("M-jul", ["jul-i", "jul-0", "jul-1"]), ("M-moms", ["moms"])]
    assert (planned[1].from_date, planned[1].to_date) == ("2025-06-30", "2025-08-12")

  def test_never_guesses_which_of_two_verifikat_holds_which_rows(self) -> None:
    rows = [r("a", "2026-02-12", -101465), r("b", "2026-02-12", -34582), r("c", "2026-02-12", -27506)]
    assert plan(rows, [v("M1", "2026-02-12", -101465), v("M2", "2026-02-12", -62088)]) == []
    # Nor when the rows' dates would cut: two verifikat of one day have no order of their own.
    apart = [r("a", "2026-02-10", -100), r("b", "2026-02-12", -200)]
    assert plan(apart, [v("M1", "2026-02-12", -100), v("M2", "2026-02-12", -200)]) == []

  def test_takes_the_one_verifikat_equal_to_the_rows_beside_an_annulment_pair_that_cancels_itself(self) -> None:
    rows = [r("a", "2025-10-13", -11393), r("b", "2025-10-13", -227), r("c", "2025-10-13", -129)]
    entries = [v("M99", "2025-10-13", 11712), v("M58", "2025-10-13", -11712), v("M100", "2025-10-13", -11749)]
    assert shape(plan(rows, entries)) == [("M100", ["a", "b", "c"])]

  def test_splits_two_months_at_the_change_of_date_when_a_summary_is_dated_after_the_next_months_interest_row(self) -> None:
    # September's summary is dated 9 October, after the interest rows of 4 October that belong to October's summary; an
    # annulment pair sits beside October's.
    rows = [
      r("sep-ranta", "2025-09-06", 94),
      r("sep-prel", "2025-09-12", -11393),
      r("sep-skatt", "2025-09-12", -227),
      r("sep-ag", "2025-09-12", -129),
      r("okt-korr", "2025-10-04", -78),
      r("okt-ranta", "2025-10-04", 62),
      r("okt-prel", "2025-10-13", -11393),
      r("okt-skatt", "2025-10-13", -227),
      r("okt-ag", "2025-10-13", -129),
    ]
    entries = [v("M30", "2025-10-09", -11655), v("M99", "2025-10-13", 11712), v("M58", "2025-10-13", -11712), v("M100", "2025-10-13", -11765)]
    assert shape(plan(rows, entries)) == [
      ("M30", ["sep-ranta", "sep-ag", "sep-prel", "sep-skatt"]),
      ("M100", ["okt-korr", "okt-ranta", "okt-ag", "okt-prel", "okt-skatt"]),
    ]

  def test_refuses_a_split_that_does_not_fit_at_a_change_of_date(self) -> None:
    rows = [r("a", "2026-03-05", 50), r("b", "2026-03-12", -17291), r("c", "2026-03-20", 10), r("d", "2026-04-12", -13753)]
    # Neither 50, 50-17291 nor 50-17291+10 is the first verifikat.
    assert plan(rows, [v("M1", "2026-03-25", -17200), v("M2", "2026-04-12", -13784)]) == []

  def test_refuses_verifikat_that_do_not_cancel_evenly(self) -> None:
    entries = [v("X1", "2026-03-12", 500), v("X2", "2026-03-12", -500), v("X3", "2026-03-12", -500)]
    assert plan([r("a", "2026-03-12", -500)], entries) == []

  def test_is_exact_to_the_ore(self) -> None:
    rows = [r("a", "2026-03-12", -17291), r("b", "2026-03-12", -13753)]
    assert plan(rows, [v("M", "2026-03-12", "-31044.01")]) == []

  def test_proposes_nothing_when_the_ledger_holds_no_verifikat_for_the_rows(self) -> None:
    assert plan([r("a", "2026-03-12", -17291), r("b", "2026-04-12", -17291)], []) == []

  def test_skips_a_segment_with_a_row_that_cannot_be_linked_and_keeps_it_out_of_later_segments(self) -> None:
    july, july_entry = month("jul", "2025-07-05", "2025-07-14", [-33682, -25746], 91)
    august, august_entry = month("aug", "2025-08-02", "2025-08-18", [-16841, -12873], 74)
    dead_linked = [replace(row, linkable=False) if i == 1 else row for i, row in enumerate(july)]
    assert [p.journal_entry_id for p in plan([*dead_linked, *august], [july_entry, august_entry])] == ["M-aug"]

  def test_skips_a_reversed_verifikat(self) -> None:
    assert plan([r("a", "2026-03-12", -17291)], [v("M", "2026-03-12", -17291, False)]) == []

  def test_stops_at_the_n_to_1_link_cap(self) -> None:
    rows = [r(f"row-{i}", "2026-12-31", -100) for i in range(MAX_PLAN_ROWS_PER_ENTRY + 1)]
    assert plan(rows, [v("B1", "2026-12-31", -100 * len(rows))]) == []
    fifty = rows[:MAX_PLAN_ROWS_PER_ENTRY]
    assert len(plan(fifty, [v("B1", "2026-12-31", -100 * len(fifty))])) == 1

  def test_never_proposes_rows_that_only_cancel_each_other_and_links_the_interest_the_verifikat_really_holds(self) -> None:
    # The payment in and the charges it paid are booked outside 1630 and net to zero; the only verifikat on 1630 is the
    # month's interest.
    rows = [
      r("moms", "2025-09-12", -5579),
      r("ag", "2025-09-12", -5734),
      r("skatt", "2025-09-12", -9426),
      r("in", "2025-09-12", 20739),
      r("ranta", "2025-10-04", 1),
    ]
    assert shape(plan(rows, [v("R10", "2025-10-10", 1)])) == [("R10", ["ranta"])]

  def test_refuses_a_run_with_a_part_that_nets_to_zero(self) -> None:
    # crm#1004: the 1630 verifikat holds the employer contribution, but the same day also has a payment in equal to two
    # other charges, booked elsewhere.
    rows = [r("ag", "2026-03-12", -1306), r("skatt", "2026-03-12", -9426), r("prel", "2026-03-12", -5352), r("in", "2026-03-12", 14778)]
    assert plan(rows, [v("X", "2026-03-12", -1306)]) == []

  def test_leaves_rows_that_cancel_each_other_on_a_day_of_their_own_out_of_the_next_link(self) -> None:
    rows = [r("ranta", "2025-10-04", 62), r("korr", "2025-10-04", -62), r("prel", "2025-10-13", -11393), r("skatt", "2025-10-13", -227)]
    assert shape(plan(rows, [v("M", "2025-10-13", -11620)])) == [("M", ["prel", "skatt"])]

  def test_ignores_zero_amounts_on_either_side(self) -> None:
    rows = [r("zero", "2026-01-03", 0), r("a", "2026-01-19", -48187)]
    assert shape(plan(rows, [v("D2", "2026-01-01", 0), v("M", "2026-01-19", -48187)])) == [("M", ["a"])]
    # On the day of the link too, where a zero would count as a part that nets to zero.
    assert shape(plan([r("zero", "2026-01-19", 0), rows[1]], [v("M", "2026-01-19", -48187)])) == [("M", ["a"])]
