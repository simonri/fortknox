"""Port of src/lib/transactions/__tests__/voucher-bank-leg.test.ts (23 cases): the room a verifikat's bank leg has left
for one more bank row (GitHub #3507), the rule every linking door measures with. The holders are read from real rows."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.reconciliation.rows import bank_lines, cash_account, entry, failing_statements, junction, transaction
from api.transactions.voucher_bank_leg import (
  BANK_LEG_ROOM_TOLERANCE,
  BankLegHolder,
  BankLegVerdict,
  bank_leg_consumed_message,
  bank_leg_direction_message,
  bank_leg_room,
  books_direction,
  fits_bank_leg,
  holders_on_account,
  read_bank_leg_holders,
)
from sqlalchemy.ext.asyncio import AsyncSession


def d(value: Any) -> Decimal:
  return Decimal(str(value))


def sek(debit: Any, credit: Any, **over: Any) -> dict[str, Any]:
  return {"debit_amount": d(debit), "credit_amount": d(credit), **over}


def holder(amount: Any, *, currency: str = "SEK", cash_account_id: str | None = "ca-1930") -> BankLegHolder:
  return BankLegHolder(f"tx-{amount}", d(amount), currency, cash_account_id)


class TestBankLegRoom:
  def test_splits_what_the_verifikat_books_and_what_the_holders_take_by_direction(self) -> None:
    room = bank_leg_room([sek(3000, 0), sek(0, 200)], [holder(2800), holder(-200)], "SEK")
    assert (room.booked_in, room.booked_out, room.held_in, room.held_out) == (3000, -200, 2800, -200)
    assert (room.measurable, room.debits, room.credits) == (True, True, True)

  def test_measures_a_foreign_account_in_amount_in_currency_never_the_sek_column(self) -> None:
    room = bank_leg_room([sek(11500, 0, currency="EUR", amount_in_currency=d(1000))], [], "EUR")
    assert (room.booked_in, room.measurable) == (1000, True)

  def test_is_not_measurable_when_a_line_has_no_amount_in_the_currency(self) -> None:
    assert bank_leg_room([sek(11500, 0)], [], "EUR").measurable is False


SALE = bank_leg_room([sek(2800, 0)], [], "SEK")


class TestFitsBankLeg:
  def test_refuses_a_second_2800_on_a_2800_verifikat_a_first_row_holds(self) -> None:
    taken = bank_leg_room([sek(2800, 0)], [holder(2800)], "SEK")
    assert fits_bank_leg(taken, d(2800)) == BankLegVerdict(False, d(2800), d(2800), d(0))

  def test_takes_instalments_until_the_leg_is_used_up(self) -> None:
    def after(*held: int) -> BankLegVerdict:
      return fits_bank_leg(bank_leg_room([sek(0, 2800)], [holder(h) for h in held], "SEK"), d(-1400))

    assert after().fits is True
    assert after(-1400).fits is True
    third = after(-1400, -1400)
    assert (third.fits, third.remaining) == (False, 0)

  def test_lets_the_first_row_in_a_direction_through_whatever_its_size(self) -> None:
    assert fits_bank_leg(SALE, d("2800.42")).fits is True
    assert fits_bank_leg(SALE, d(3000)).fits is True

  def test_keeps_the_one_ore_fuzzy_band_and_nothing_more_once_another_row_holds_the_leg(self) -> None:
    half = bank_leg_room([sek(2800, 0)], [holder(1400)], "SEK")
    assert fits_bank_leg(half, d("1400.01")).fits is True
    over = fits_bank_leg(half, d("1400.02"))
    assert (over.fits, over.held, over.remaining) == (False, 1400, 1400)
    assert BANK_LEG_ROOM_TOLERANCE < d("0.02")

  def test_leaves_a_verifikat_that_books_nothing_in_the_row_direction_to_the_bank_anchor_guard(self) -> None:
    assert fits_bank_leg(SALE, d(-500)).fits is True

  def test_never_lets_a_deposit_take_the_room_of_a_payout(self) -> None:
    both = bank_leg_room([sek(2800, 0), sek(0, 500)], [holder(2800)], "SEK")
    assert fits_bank_leg(both, d(100)).fits is False
    assert fits_bank_leg(both, d(-500)).fits is True

  def test_widens_the_room_by_an_overrun_in_the_row_direction_only(self) -> None:
    room = bank_leg_room([sek(1000, 0)], [holder(500)], "SEK")
    assert fits_bank_leg(room, d(505)).fits is False
    assert fits_bank_leg(room, d(505), d(5)).fits is True
    assert fits_bank_leg(room, d(505), d(-5)).fits is False

  def test_takes_the_first_row_of_an_unmeasurable_verifikat_and_refuses_the_next_one_in_the_same_direction(self) -> None:
    assert fits_bank_leg(bank_leg_room([sek(11500, 0)], [], "EUR"), d(1000)).fits is True
    held = bank_leg_room([sek(11500, 0)], [holder(1000, currency="EUR")], "EUR")
    assert fits_bank_leg(held, d(1000)) == BankLegVerdict(False, None, d(1000), None)

  def test_lets_a_zero_row_through(self) -> None:
    assert fits_bank_leg(bank_leg_room([sek(2800, 0)], [holder(2800)], "SEK"), d(0)).fits is True


class TestBooksDirection:
  """The bank-anchor guard asked before the write (crm#1583). NET: a Stripe balance moved over net, 639.31 in debet on
  1686 and nothing in kredit."""

  NET = bank_leg_room([sek("639.31", 0)], [], "SEK")

  def test_takes_a_deposit_on_a_verifikat_in_debet_and_refuses_a_fee_row_it_books_nothing_in_kredit_for(self) -> None:
    assert books_direction(self.NET, d(595)) is True
    assert books_direction(self.NET, d("-64.5")) is False

  def test_takes_the_fees_once_the_verifikat_books_them_in_kredit_on_the_account(self) -> None:
    gross = bank_leg_room([sek(724, 0), sek(0, "84.69")], [], "SEK")
    assert books_direction(gross, d(129)) is True
    assert books_direction(gross, d("-64.5")) is True

  def test_reads_the_sek_columns_so_an_unmeasurable_foreign_line_still_answers(self) -> None:
    eur = bank_leg_room([sek(11500, 0)], [], "EUR")
    assert (eur.measurable, books_direction(eur, d(1000)), books_direction(eur, d(-1000))) == (False, True, False)

  def test_takes_a_zero_row_on_any_line(self) -> None:
    assert books_direction(self.NET, d(0)) is True

  def test_names_the_verifikat_the_missing_side_and_the_way_through_in_swedish(self) -> None:
    message = bank_leg_direction_message(voucher_label="A2", account_number="1686", amount=d("-64.50"))
    assert message == (
      "Verifikat A2 bokför inget uttag (kredit) på 1686, så transaktionen på -64.5 kan inte kopplas dit: en insättning ska stå i debet på bankkontot och ett uttag i kredit. Är den en egen affärshändelse, bokför den som ett eget verifikat. Bokför verifikatet flera transaktioner netto (till exempel en Stripe-utbetalning med avgifter), rätta det så att insättningarna står i debet och uttagen i kredit på 1686; då ryms alla transaktionerna."  # noqa: E501
    )
    assert "ingen insättning (debet)" in bank_leg_direction_message(voucher_label="A2", account_number="1686", amount=d(129))


class TestHoldersOnAccount:
  HOLDERS = (holder(100), holder(200, cash_account_id="ca-1940"), holder(300, cash_account_id=None), holder(400, currency="EUR"))

  def test_keeps_the_same_cash_account_and_unbound_legacy_holders_in_the_same_currency(self) -> None:
    assert [h.amount for h in holders_on_account(self.HOLDERS, cash_account_id="ca-1930", currency="SEK")] == [100, 300]

  def test_keeps_only_unbound_holders_for_an_unbound_row(self) -> None:
    assert [h.amount for h in holders_on_account(self.HOLDERS, cash_account_id=None, currency="SEK")] == [300]


@pytest.mark.asyncio
class TestReadBankLegHolders:
  async def test_reads_bank_line_slices_and_pointers_counts_a_row_anchored_both_ways_once_and_leaves_the_excluded_rows_out(self, session: AsyncSession) -> None:
    s: Seeded = await seed_company(session)
    cash = await cash_account(session, s.company_id, "1930")
    on = date(2026, 6, 1)
    je_1 = await entry(session, s, 1, bank_lines(3000), on=on)
    je_2 = await entry(session, s, 2, bank_lines(-300), on=on)
    tx_a = await transaction(session, s, 1400, on, cash_account_id=cash)
    await junction(session, s, tx_a, je_1, 1400)
    # The same row also points at je_1: its whole amount counts, once.
    tx_b = await transaction(session, s, 900, on, cash_account_id=cash, journal_entry_id=je_1)
    await junction(session, s, tx_b, je_1, 500)
    tx_c = await transaction(session, s, -300, on, journal_entry_id=je_2)
    tx_self = await transaction(session, s, 50, on, cash_account_id=cash)
    await junction(session, s, tx_self, je_1, 50)
    # A clearing anchor is not the booking of a bank line.
    await junction(session, s, tx_a, je_2, 5, role="clearing")

    read = await read_bank_leg_holders(session, s.company_id, [str(je_1), str(je_2)], [str(tx_self)])
    assert read == {
      str(je_1): [BankLegHolder(str(tx_b), d(900), "SEK", str(cash)), BankLegHolder(str(tx_a), d(1400), "SEK", str(cash))],
      str(je_2): [BankLegHolder(str(tx_c), d(-300), "SEK", None)],
    }
    # Another company's verifikat has no holders here.
    assert await read_bank_leg_holders(session, uuid4(), [str(je_1)]) == {}

  @pytest.mark.parametrize("pattern", ["FROM transaction_voucher_links", "FROM transactions"])
  async def test_answers_none_when_the_slices_or_the_pointers_cannot_be_read(self, session: AsyncSession, pattern: str) -> None:
    async with failing_statements(session, pattern, "timeout", "P0001"):
      assert await read_bank_leg_holders(session, uuid4(), [str(uuid4())]) is None


class TestBankLegConsumedMessage:
  def test_names_the_verifikat_what_it_books_what_is_held_and_what_to_do_in_swedish(self) -> None:
    verdict = BankLegVerdict(False, d(2800), d(2800), d(0))
    assert bank_leg_consumed_message(voucher_label="A-17", account_number="1930", amount=d(2800), verdict=verdict) == (
      "Verifikat A-17 bokför 2800 på 1930, och 2800 av det är redan kopplat till andra transaktioner (kvar: 0). Transaktionen på 2800 ryms inte i verifikatet. Är den en egen affärshändelse, bokför den som ett eget verifikat. Är den andra kopplingen fel, koppla bort den transaktionen först."  # noqa: E501
    )

  def test_speaks_of_the_rows_of_a_bulk_link_together_at_their_sum(self) -> None:
    verdict = BankLegVerdict(False, d(-2800), d(-2800), d(0))
    assert bank_leg_consumed_message(voucher_label="A-17", account_number="1930", amount=d(-2800), verdict=verdict, row_count=2) == (
      "Verifikat A-17 bokför -2800 på 1930, och -2800 av det är redan kopplat till andra transaktioner (kvar: 0). De 2 transaktionerna på sammanlagt -2800 ryms inte i verifikatet. Är de egna affärshändelser, bokför dem som egna verifikat. Är den andra kopplingen fel, koppla bort den transaktionen först."  # noqa: E501
    )
