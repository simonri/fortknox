"""src/lib/bokslut/arsredovisning/__tests__/ledger-fixed-asset-notes.test.ts: the fixed-asset notes read from the ledger."""

from collections.abc import Sequence
from decimal import Decimal

import pytest
from api.annual_report.ledger_fixed_asset_notes import (
  PostGrossMovement,
  WriteDownsOutsideRegister,
  WriteDownVoucher,
  WriteDownVoucherLine,
  build_financial_fixed_assets_note,
  build_tangible_impairment_note,
  gross_movements_by_post,
  tangible_impairment_balance,
  without_internal_movements,
  write_downs_outside_register_by_post,
)
from api.annual_report.trial_balance import TrialBalanceRow
from api.annual_report.types import NoteEntry
from api.closing.asset_write_downs import WriteDownMovement

BYGG = "ByggnaderMark"
INV = "Inventarier"
MINUS = chr(0x2212)


def plain(note: NoteEntry | None) -> str:
  """The PDF groups thousands with a no-break space; compare with plain ones."""
  assert note
  return note["body"].replace(chr(0x00A0), " ")


def row(account_number: str, account_name: str, opening: int, debit: int, credit: int) -> TrialBalanceRow:
  closing = opening + debit - credit
  return {
    "account_number": account_number,
    "account_name": account_name,
    "opening_debit": Decimal(max(opening, 0)),
    "opening_credit": Decimal(max(-opening, 0)),
    "period_debit": Decimal(debit),
    "period_credit": Decimal(credit),
    "closing_debit": Decimal(max(closing, 0)),
    "closing_credit": Decimal(max(-closing, 0)),
  }


def booked(opening: int = 0, written_down: int = 0, reversed_: int = 0, disposed: int = 0, closing: int = 0) -> WriteDownMovement:
  return WriteDownMovement(*(Decimal(value) for value in (opening, written_down, reversed_, disposed, closing)))


def beyond(opening: int, written: int, released: int, closing: int, accounts: Sequence[str]) -> WriteDownsOutsideRegister:
  return WriteDownsOutsideRegister(Decimal(opening), Decimal(written), Decimal(released), Decimal(closing), tuple(accounts))


def post_of(account: str) -> str | None:
  if "1100" <= account < "1200":
    return BYGG
  return INV if "1200" <= account < "1300" else None


class TestBuildFinancialFixedAssetsNote:
  def test_rolls_each_balance_sheet_post_forward_with_its_impairments(self) -> None:
    note = build_financial_fixed_assets_note(
      [
        row("1310", "Andelar i koncernföretag", 100_000, 50_000, 0),
        row("1318", "Ackumulerade nedskrivningar av andelar i koncernföretag", -20_000, 0, 10_000),
        row("1350", "Andelar och värdepapper i andra företag", 5_000, 0, 5_000),
        row("1930", "Företagskonto", 1, 1, 1),
      ],
      4,
    )
    body = plain(note)
    assert note
    assert (note["number"], note["title"]) == (4, "Finansiella anläggningstillgångar")
    assert "Andelar i koncernföretag\n  Ingående anskaffningsvärde: 100 000 kr" in body
    assert "  Tillkommande: 50 000 kr" in body
    assert "  Utgående anskaffningsvärde: 150 000 kr" in body
    assert f"  Årets nedskrivningar: {MINUS}10 000 kr" in body
    assert f"  Utgående nedskrivningar: {MINUS}30 000 kr" in body
    assert "  Utgående redovisat värde: 120 000 kr" in body
    assert "Andra långfristiga värdepappersinnehav\n  Ingående anskaffningsvärde: 5 000 kr" in body
    assert "Företagskonto" not in body

  def test_is_absent_without_financial_fixed_assets_and_leaves_the_deferred_tax_asset_to_its_own_note(self) -> None:
    assert build_financial_fixed_assets_note([row("1930", "Företagskonto", 1_000, 0, 0)], 3) is None
    assert build_financial_fixed_assets_note([row("1370", "Uppskjuten skattefordran", 4_000, 0, 0)], 3) is None


class TestImpairmentsOfIntangibleAndTangibleFixedAssets:
  ROWS = (
    row("1220", "Inventarier och verktyg", 80_000, 0, 0),
    row("1229", "Ackumulerade avskrivningar på inventarier och verktyg", -20_000, 0, 16_000),
    row("1228", "Ackumulerade nedskrivningar på inventarier och verktyg", 0, 0, 5_000),
  )

  def test_reads_the_accumulated_impairments_which_the_asset_register_does_not_carry(self) -> None:
    assert tangible_impairment_balance(self.ROWS) == -5_000

  def test_discloses_the_years_impairments_per_account(self) -> None:
    note = build_tangible_impairment_note(self.ROWS, 5)
    body = plain(note)
    assert note
    assert note["title"] == "Nedskrivningar av anläggningstillgångar"
    assert "Ackumulerade nedskrivningar på inventarier och verktyg" in body
    assert f"  Årets nedskrivningar: {MINUS}5 000 kr" in body
    assert "avskrivningar på inventarier" not in body

  def test_is_absent_without_impairments(self) -> None:
    assert build_tangible_impairment_note(self.ROWS[:2], 5) is None

  def test_discloses_only_what_the_register_did_not_book_and_nothing_when_it_booked_it_all(self) -> None:
    """One source per nedskrivning: what the register booked on 1228 is in the register roll-forward."""
    everything = {"1228": booked(written_down=5_000, closing=5_000)}
    assert build_tangible_impairment_note(self.ROWS, 5, everything) is None
    assert tangible_impairment_balance(self.ROWS, everything) == 0

    part = {"1228": booked(written_down=3_000, closing=3_000)}
    body = plain(build_tangible_impairment_note(self.ROWS, 5, part))
    assert "utanför anläggningsregistret" in body
    assert f"  Årets nedskrivningar: {MINUS}2 000 kr" in body
    assert tangible_impairment_balance(self.ROWS, part) == -2_000

  def test_leaves_out_an_account_where_the_register_holds_more_than_the_ledger_for_the_tie_out_to_report(self) -> None:
    more = {"1228": booked(written_down=8_000, closing=8_000)}
    assert build_tangible_impairment_note(self.ROWS, 5, more) is None
    assert tangible_impairment_balance(self.ROWS, more) == 0


class TestWriteDownsOutsideRegisterByPost:
  """K2: the table of a post shows every nedskrivning of the post, so what the ledger holds beyond the register is summed per
  post, not judged per account."""

  REGISTERED = {"1118": booked(opening=100_000, written_down=50_000, reversed_=20_000, closing=130_000)}

  def test_sums_what_each_posts_write_down_accounts_hold_beyond_the_register(self) -> None:
    rows = [
      row("1118", "Ackumulerade nedskrivningar på byggnader", -100_000, 20_000, 61_000),
      row("1158", "Ackumulerade nedskrivningar på markanläggningar", -4_000, 0, 5_000),
      row("1228", "Ackumulerade nedskrivningar på inventarier", 0, 0, 7_000),
      row("1110", "Byggnader", 1_000_000, 0, 0),
    ]
    assert write_downs_outside_register_by_post(rows, self.REGISTERED, post_of) == {
      BYGG: beyond(4_000, 16_000, 0, 20_000, ["1118", "1158"]),
      INV: beyond(0, 7_000, 0, 7_000, ["1228"]),
    }

  def test_is_empty_for_a_post_the_register_explains_in_full(self) -> None:
    rows = [row("1118", "Ackumulerade nedskrivningar på byggnader", -100_000, 20_000, 50_000)]
    assert write_downs_outside_register_by_post(rows, self.REGISTERED, post_of) == {}

  def test_nets_a_movement_between_two_accounts_of_one_post_which_no_single_account_explains(self) -> None:
    # The register holds 20 000 on 1158; 6 000 of it was moved out by hand, and 1118 holds 40 000 from before, 10 000 of it
    # reversed by hand. 1158 alone would not add up (the register holds more than the ledger).
    rows = [
      row("1118", "Ackumulerade nedskrivningar på byggnader", -40_000, 10_000, 0),
      row("1158", "Ackumulerade nedskrivningar på markanläggningar", -20_000, 6_000, 0),
    ]
    by_post = write_downs_outside_register_by_post(rows, {"1158": booked(opening=20_000, closing=20_000)}, post_of)
    assert by_post == {BYGG: beyond(40_000, 0, 16_000, 24_000, ["1118", "1158"])}

  def test_leaves_out_a_post_whose_sum_does_not_add_up_as_a_write_down_for_the_ledger_note_and_the_tie_out(self) -> None:
    rows = [row("1118", "Ackumulerade nedskrivningar på byggnader", -100_000, 20_000, 30_000)]
    assert write_downs_outside_register_by_post(rows, self.REGISTERED, post_of) == {}

  def test_keeps_the_accounts_of_a_post_whose_remainders_cancel_so_the_ledger_note_does_not_show_the_nedskrivning_again(self) -> None:
    # The register holds 50 000 on 1118; the ledger holds it on 1158.
    rows = [
      row("1118", "Ackumulerade nedskrivningar på byggnader", 0, 0, 0),
      row("1158", "Ackumulerade nedskrivningar på markanläggningar", -50_000, 0, 0),
    ]
    on_other_account = {"1118": booked(opening=50_000, closing=50_000)}
    by_post = write_downs_outside_register_by_post(rows, on_other_account, post_of)
    assert by_post == {BYGG: beyond(0, 0, 0, 0, ["1118", "1158"])}
    # The post's table shows the register's 50 000; without its accounts the ledger note is empty.
    outside_table = [r for r in rows if r["account_number"] not in by_post[BYGG].accounts]
    assert build_tangible_impairment_note(outside_table, 3, on_other_account) is None

  def test_takes_the_registers_write_down_off_the_post_also_when_the_trial_balance_no_longer_lists_its_account(self) -> None:
    # 130 000 written down through the register on 1118 and moved by hand to 1158; 1118 has nothing left and is not in the
    # trial balance.
    rows = [row("1158", "Ackumulerade nedskrivningar på markanläggningar", -130_000, 0, 0)]
    by_post = write_downs_outside_register_by_post(rows, {"1118": booked(opening=130_000, closing=130_000)}, post_of)
    assert by_post == {BYGG: beyond(0, 0, 0, 0, ["1158", "1118"])}

  def test_reads_an_account_that_is_in_the_trial_balance_by_its_name_only(self) -> None:
    # 1238 holds the accumulated avskrivningar of an asset (60 000) and the 30 000 the register wrote down on it. It is no
    # write-down account by name, so nothing on it is read as a nedskrivning beyond the register.
    rows = [row("1238", "Ackumulerade avskrivningar, lånade inventarier", -90_000, 0, 30_000)]
    assert write_downs_outside_register_by_post(rows, {"1238": booked(written_down=30_000, closing=30_000)}, post_of) == {}

  @pytest.mark.parametrize(("written", "released", "both"), [(10_000, 10_000, True), (10_000, 0, False), (0, 10_000, False)])
  def test_tells_when_a_post_was_both_credited_and_debited_beyond_the_register(self, written: int, released: int, both: bool) -> None:
    assert beyond(0, written, released, 0, []).has_both_movements() is both


class TestGrossMovementsByPost:
  def test_splits_the_years_movement_in_anskaffningsvarden_and_avskrivningar_and_leaves_the_write_down_accounts_out(self) -> None:
    rows = [
      row("1110", "Byggnader", 1_000_000, 80_000, 30_000),
      row("1119", "Ackumulerade avskrivningar på byggnader", -200_000, 5_000, 45_000),
      row("1118", "Ackumulerade nedskrivningar på byggnader", -50_000, 0, 10_000),
      row("1930", "Företagskonto", 100_000, 500, 0),
      row("2099", "Årets resultat", 0, 0, 1),
    ]
    movements = gross_movements_by_post(rows, post_of, accumulated_accounts=set(), write_down_accounts=set())
    assert movements == {BYGG: PostGrossMovement(Decimal(50_000), Decimal(40_000))}

  def test_knows_an_accumulated_account_by_the_register_when_its_name_does_not_say_so_and_a_write_down_account_it_wrote_down_on(self) -> None:
    rows = [
      row("1220", "Inventarier", 60_000, 8_000, 0),
      row("1225", "Värdeminskning inventarier", -12_000, 0, 15_000),
      row("1226", "Värdejustering inventarier", 0, 0, 4_000),
    ]
    known = gross_movements_by_post(rows, post_of, accumulated_accounts={"1225"}, write_down_accounts={"1226"})
    assert known[INV] == PostGrossMovement(Decimal(8_000), Decimal(15_000))
    # Without the register both are read as anskaffningsvärden: the names say nothing.
    unknown = gross_movements_by_post(rows, post_of, accumulated_accounts=set(), write_down_accounts=set())
    assert unknown[INV] == PostGrossMovement(Decimal(-11_000), Decimal(0))

  def test_cannot_tell_avskrivningar_from_nedskrivningar_on_an_account_that_holds_both(self) -> None:
    shared = [row("1220", "Inventarier", 60_000, 0, 0), row("1228", "Ackumulerade nedskrivningar på inventarier", -30_000, 0, 12_000)]
    neither = PostGrossMovement(Decimal(0), None)
    assert gross_movements_by_post(shared, post_of, accumulated_accounts={"1228"}, write_down_accounts=set())[INV] == neither
    combined = [row("1229", "Ackumulerade av- och nedskrivningar på inventarier", -30_000, 0, 12_000)]
    assert gross_movements_by_post(combined, post_of, accumulated_accounts=set(), write_down_accounts=set())[INV] == neither


type Line = tuple[str, int, int]


def voucher(voucher_id: str, *lines: Line, reverses_id: str | None = None, source_type: str | None = None) -> WriteDownVoucher:
  return WriteDownVoucher(
    id=voucher_id,
    reverses_id=reverses_id,
    source_type=source_type,
    lines=[WriteDownVoucherLine(account, Decimal(debit), Decimal(credit)) for account, debit, credit in lines],
  )


class TestWithoutInternalMovements:
  @staticmethod
  def _left(written: int, released: int, *vouchers: WriteDownVoucher, accounts: Sequence[str] = ("1118", "1158")) -> tuple[Decimal, Decimal]:
    """The post's (written, released) once the internal movements are out; its opening and closing always stand."""
    outside = beyond(30_000, written, released, 30_000 + written - released, accounts)
    result = without_internal_movements({BYGG: outside}, vouchers)[BYGG]
    assert (result.opening, result.closing, result.accounts) == (outside.opening, outside.closing, outside.accounts)
    return result.written, result.released

  def test_takes_out_a_movement_between_two_write_down_accounts_of_the_post(self) -> None:
    assert self._left(10_000, 10_000, voucher("v1", ("1118", 10_000, 0), ("1158", 0, 10_000))) == (0, 0)

  def test_takes_out_a_verifikat_and_its_storno_both_in_the_year(self) -> None:
    original = voucher("v1", ("7720", 5_000, 0), ("1118", 0, 5_000))
    storno = voucher("v2", ("1118", 5_000, 0), ("7720", 0, 5_000), reverses_id="v1")
    assert self._left(5_000, 5_000, original, storno) == (0, 0)

  def test_keeps_a_nedskrivning_and_an_aterforing_that_are_their_own_verifikat_whatever_their_amounts(self) -> None:
    # 10 000 written down in June and 10 000 of an older one reversed in December.
    down = voucher("v1", ("7720", 10_000, 0), ("1118", 0, 10_000))
    back = voucher("v2", ("1158", 10_000, 0), ("7780", 0, 10_000))
    assert self._left(10_000, 10_000, down, back) == (10_000, 10_000)

  def test_takes_out_the_moved_part_of_a_verifikat_only_and_never_more_than_the_accounts_moved_beyond_the_register(self) -> None:
    # One verifikat writes 8 000 down on 1158 and moves 2 000 there from 1118.
    mixed = voucher("v1", ("1118", 2_000, 0), ("1158", 0, 10_000), ("7720", 8_000, 0))
    assert self._left(10_000, 2_000, mixed) == (8_000, 0)
    # A register write-down reversed by storno is in neither side beyond the register.
    original = voucher("v1", ("7720", 5_000, 0), ("1118", 0, 5_000))
    storno = voucher("v2", ("1118", 5_000, 0), ("7720", 0, 5_000), reverses_id="v1")
    assert self._left(0, 3_000, original, storno) == (0, 3_000)

  def test_keeps_a_nedskrivning_and_an_aterforing_booked_in_one_verifikat_each_against_the_result(self) -> None:
    # 10 000 written down on 1118 and 6 000 of an older one on 1158 reversed, in the same verifikat. Nothing moved between
    # the two accounts.
    both = voucher("v1", ("7720", 10_000, 0), ("1118", 0, 10_000), ("1158", 6_000, 0), ("7780", 0, 6_000))
    assert self._left(10_000, 6_000, both) == (10_000, 6_000)

  def test_does_not_read_a_years_ingaende_balans_as_a_movement(self) -> None:
    # An opening verifikat that debits one write-down account and credits another (a balance carried in on the wrong side)
    # nets nothing out of the year's own nedskrivning and återföring.
    opening = voucher("ib", ("1118", 7_000, 0), ("1158", 0, 7_000), source_type="opening_balance")
    down = voucher("v1", ("7720", 7_000, 0), ("1118", 0, 7_000))
    back = voucher("v2", ("1158", 7_000, 0), ("7780", 0, 7_000))
    assert self._left(7_000, 7_000, opening, down, back) == (7_000, 7_000)

  def test_reads_a_storno_whose_original_is_not_among_the_years_verifikat_as_it_stands(self) -> None:
    storno = voucher("v2", ("1118", 5_000, 0), ("7720", 0, 5_000), reverses_id="v-last-year")
    assert self._left(4_000, 5_000, storno) == (4_000, 5_000)

  def test_looks_only_at_the_posts_own_write_down_accounts(self) -> None:
    # A movement between write-down accounts of two posts is a decrease in one and an increase in the other.
    moved = voucher("v1", ("1118", 10_000, 0), ("1228", 0, 10_000))
    assert self._left(0, 10_000, moved, accounts=("1118",)) == (0, 10_000)
