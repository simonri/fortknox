"""Port of src/lib/pos-sales/__tests__/payout-match.test.ts (19): the Swish rule (exact to the öre, the lag window, one receipt per
row, the weekend, booked rows first) and the card rule (one day, Friday and Saturday on Monday, the larger payout the running
balance catches, a day paid once). Generated fortnights are compared with the TS in tests/parity/webshops."""

from dataclasses import replace
from decimal import Decimal

from api.webshop_orders.pos_payout_match import (
  CARD_BALANCE_FIT,
  CARD_RUN_FIT,
  CardMatch,
  PayoutBankRow,
  PayoutCardDay,
  PayoutMatch,
  PayoutSwishReceipt,
  SwishMatch,
  match_pos_payouts,
)

CONN = "conn-cafe-exempel"


def receipt(number: str, amount: str, paid_on: str) -> PayoutSwishReceipt:
  return PayoutSwishReceipt(day_id=f"day-{paid_on}", connection_id=CONN, business_date=paid_on, number=number, paid_on=paid_on, amount=Decimal(amount))


def swish_row(id_: str, date: str, amount: str, *, booked: bool = False) -> PayoutBankRow:
  return PayoutBankRow(id=id_, date=date, amount=Decimal(amount), booked=booked, swish=True, card=booked)


def card_row(id_: str, date: str, amount: int, *, booked: bool = False) -> PayoutBankRow:
  return PayoutBankRow(id=id_, date=date, amount=Decimal(amount), booked=booked, swish=booked, card=True)


def day(business_date: str, card: str | int, connection_id: str = CONN) -> PayoutCardDay:
  return PayoutCardDay(day_id=f"day-{connection_id}-{business_date}", connection_id=connection_id, business_date=business_date, card=Decimal(card))


def swish(receipts: list[PayoutSwishReceipt], *rows: PayoutBankRow) -> dict[str, PayoutMatch]:
  return match_pos_payouts(card_days=[], receipts=receipts, rows=rows)


def card(days: list[PayoutCardDay], *rows: PayoutBankRow) -> dict[str, PayoutMatch]:
  return match_pos_payouts(card_days=days, receipts=[], rows=rows)


def card_match(matches: dict[str, PayoutMatch], id_: str) -> CardMatch:
  match = matches[id_]
  assert isinstance(match, CardMatch)
  return match


def numbers(matches: dict[str, PayoutMatch]) -> list[str]:
  return sorted(m.receipt_number for m in matches.values() if isinstance(m, SwishMatch))


class TestSwish:
  def test_matches_a_row_to_the_receipt_of_exactly_its_amount_gross_plus_tips(self) -> None:
    matches = swish([receipt("1834", "145.5", "2026-10-06")], swish_row("tx-1", "2026-10-06", "145.5"))
    assert matches == {
      "tx-1": SwishMatch(connection_id=CONN, day_id="day-2026-10-06", business_date="2026-10-06", receipt_number="1834", expected=Decimal("145.5"))
    }

  def test_wants_the_ore_one_ore_off_is_no_match(self) -> None:
    assert swish([receipt("1834", "145.5", "2026-10-06")], swish_row("tx-1", "2026-10-06", "145.49")) == {}

  def test_takes_receipts_paid_0_to_5_days_before_the_row_never_after_it(self) -> None:
    receipts = [receipt("7", "80", "2026-10-01")]
    assert "tx-5" in swish(receipts, swish_row("tx-5", "2026-10-06", "80"))
    assert swish(receipts, swish_row("tx-6", "2026-10-07", "80")) == {}
    assert swish(receipts, swish_row("tx-early", "2026-09-30", "80")) == {}

  def test_lets_one_receipt_explain_one_row_only(self) -> None:
    matches = swish([receipt("1834", "145.5", "2026-10-06")], *(swish_row(id_, "2026-10-06", "145.5") for id_ in ("tx-a", "tx-b")))
    assert list(matches) == ["tx-a"]

  def test_puts_a_weekend_on_monday(self) -> None:
    receipts = [receipt("201", "200", "2026-10-03"), receipt("305", "200", "2026-10-04")]
    matches = swish(receipts, *(swish_row(id_, "2026-10-05", "200") for id_ in ("tx-mon-1", "tx-mon-2")))
    assert numbers(matches) == ["201", "305"]

  def test_takes_the_closest_receipt_of_the_amount(self) -> None:
    receipts = [receipt("11", "95", "2026-10-02"), receipt("58", "95", "2026-10-05")]
    assert numbers(swish(receipts, swish_row("tx-1", "2026-10-05", "95"))) == ["58"]

  def test_lets_a_row_already_booked_against_the_tender_account_keep_its_receipt_even_a_later_one(self) -> None:
    rows = swish_row("tx-open", "2026-10-05", "145.5"), swish_row("tx-booked", "2026-10-06", "145.5", booked=True)
    assert swish([receipt("1834", "145.5", "2026-10-05")], *rows) == {}

  def test_never_returns_a_booked_row_and_never_matches_a_row_not_on_a_swish_rail(self) -> None:
    receipts = [receipt("1", "50", "2026-10-05"), receipt("2", "60", "2026-10-05")]
    rows = swish_row("tx-booked", "2026-10-05", "50", booked=True), replace(swish_row("tx-bg", "2026-10-05", "60"), swish=False)
    assert swish(receipts, *rows) == {}


WEEK = [day(f"2026-10-0{n}", 10_000) for n in (5, 6, 7, 8)] + [day("2026-10-09", 6_000)]
WEEKDAY_PAYOUTS = (("tx-tue", "2026-10-06"), ("tx-wed", "2026-10-07"), ("tx-thu", "2026-10-08"), ("tx-fri", "2026-10-09"))
MONDAY = card_row("tx-mon", "2026-10-12", 6_276)


class TestCard:
  def test_fits_a_payout_a_little_under_one_day_the_next_banking_day(self) -> None:
    assert card([day("2026-10-06", 10_000)], card_row("tx-1", "2026-10-07", 9_910)) == {
      "tx-1": CardMatch(fit="days", connection_id=CONN, day_ids=[f"day-{CONN}-2026-10-06"], business_dates=["2026-10-06"], expected=Decimal(10_000))
    }

  def test_fits_friday_and_saturday_paid_together_on_monday(self) -> None:
    matches = card(
      [day("2026-10-01", 9_000), day("2026-10-02", 12_000), day("2026-10-03", 15_000)],
      card_row("tx-thu", "2026-10-02", 8_930, booked=True),
      card_row("tx-mon", "2026-10-05", 26_730),
    )
    match = card_match(matches, "tx-mon")
    assert (match.fit, match.business_dates, match.expected) == ("days", ["2026-10-02", "2026-10-03"], 27_000)

  def test_catches_the_larger_payout_that_pays_the_open_tails_off_through_the_running_balance(self) -> None:
    """Four payouts at 99.1 % leave 90 kr of each day open; Friday's payout on Monday is 4.6 % above Friday and pays the tails
    off."""
    assert 6_276 / 6_000 > CARD_RUN_FIT[1]
    assert 6_276 / 6_360 >= CARD_BALANCE_FIT[0]
    match = card_match(card(WEEK, *(card_row(id_, date, 9_910, booked=True) for id_, date in WEEKDAY_PAYOUTS), MONDAY), "tx-mon")
    assert (match.fit, match.expected, match.business_dates[-1]) == ("balance", 6_360, "2026-10-09")

  def test_works_the_same_when_the_earlier_payouts_are_still_open_rows_of_the_same_batch(self) -> None:
    matches = card(WEEK, *(card_row(id_, date, 9_910) for id_, date in WEEKDAY_PAYOUTS), MONDAY)
    assert sorted(matches) == ["tx-fri", "tx-mon", "tx-thu", "tx-tue", "tx-wed"]
    assert (card_match(matches, "tx-tue").fit, card_match(matches, "tx-mon").fit) == ("days", "balance")

  def test_pays_a_day_once_a_second_payout_of_the_same_day_fits_nothing(self) -> None:
    matches = card([day("2026-10-06", 10_000)], card_row("tx-1", "2026-10-07", 9_910), card_row("tx-2", "2026-10-08", 9_910))
    assert list(matches) == ["tx-1"]

  def test_lets_a_booked_payout_pay_its_day_off_so_an_open_row_of_the_same_amount_fits_nothing(self) -> None:
    rows = card_row("tx-booked", "2026-10-07", 9_910, booked=True), card_row("tx-open", "2026-10-08", 9_910)
    assert card([day("2026-10-06", 10_000)], *rows) == {}

  def test_pays_nothing_off_for_a_row_that_fits_nothing(self) -> None:
    matches = card([day("2026-10-06", 10_000)], card_row("tx-odd", "2026-10-07", 5_000), card_row("tx-1", "2026-10-08", 9_910))
    assert list(matches) == ["tx-1"]

  def test_needs_one_to_five_days_between_the_business_day_and_the_payout(self) -> None:
    fits = {date: bool(card([day("2026-10-06", 10_000)], card_row("tx", date, 9_910))) for date in ("2026-10-06", "2026-10-11", "2026-10-12")}
    assert fits == {"2026-10-06": False, "2026-10-11": True, "2026-10-12": False}

  def test_stays_out_of_the_band_it_was_not_shaped_for(self) -> None:
    days = [day("2026-10-06", 10_000)]
    assert card(days, card_row("tx-low", "2026-10-07", 9_700)) == {}
    assert card(days, replace(card_row("tx-named", "2026-10-07", 9_910), card=False)) == {}

  def test_keeps_venues_apart_a_payout_fits_the_days_of_one_connection(self) -> None:
    matches = card([day("2026-10-06", 10_000, "conn-a"), day("2026-10-06", 4_000, "conn-b")], card_row("tx-b", "2026-10-07", 3_970))
    assert matches["tx-b"].connection_id == "conn-b"

  def test_leaves_a_swish_row_to_the_swish_rule(self) -> None:
    matches = match_pos_payouts(
      card_days=[day("2026-10-06", "145.5")],
      receipts=[receipt("9", "145.5", "2026-10-07")],
      rows=[replace(swish_row("tx-1", "2026-10-07", "145.5"), card=True)],
    )
    assert isinstance(matches["tx-1"], SwishMatch)
