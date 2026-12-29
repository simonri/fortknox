"""How a file's vouchers report the reverse-charge basis (port of src/lib/import/__tests__/rc-basis-pairs.test.ts)."""

from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime
from typing import Any

from api.bookkeeping.vat_entries import is_reverse_charge_basis_account
from api.sie.rc_basis_pairs import RcBasisPairEvidence, RcBasisPairFinding, rc_basis_pair_finding, rc_basis_pairs_by_account

type Lines = list[tuple[str, float]]

IMPORT_BASIS: Lines = [("4545", 1000), ("4599", -1000), ("2645", 250), ("2615", -250)]
GROUP_LEG: Lines = [("1930", -1000), ("6540", 1000), ("4500", 1000), ("4598", -1000), ("2645", 250), ("2614", -250)]


def _pairs(*entries: tuple[str, Lines]) -> dict[str, RcBasisPairEvidence]:
  vouchers = [{"date": date.fromisoformat(day), "lines": [{"account": a, "amount": n} for a, n in lines]} for day, lines in entries]
  return rc_basis_pairs_by_account(vouchers)


def _purchase(cost: str, base: float, pair: tuple[str, str] | None = None) -> Lines:
  """A reverse-charge purchase paid from the bank with its fiktiv moms at 25 %, and the basis on `pair` when given."""
  lines: Lines = [("1930", -base), (cost, base), ("2645", base / 4), ("2614", -base / 4)]
  return [*lines, (pair[0], base), (pair[1], -base)] if pair else lines


def _findings(evidence: Mapping[str, RcBasisPairEvidence], also_reporting: Iterable[str] = ()) -> dict[str, RcBasisPairFinding]:
  """The legs judged as an unconfigured chart reports them, by number, plus those whose momskod reports ruta 20-24."""
  judged = {
    account: rc_basis_pair_finding(pairs, lambda leg: is_reverse_charge_basis_account(leg) or leg in also_reporting) for account, pairs in evidence.items()
  }
  return {account: finding for account, finding in judged.items() if finding}


def _finding(accounts: list[str], vouchers: int, latest: bool) -> dict[str, Any]:
  return {"accounts": accounts, "vouchers": vouchers, "latest": latest}


class TestRcBasisPairsByAccount:
  def test_finds_the_cost_account_a_voucher_books_beside_a_bas_basis_pair_and_nothing_else(self) -> None:
    evidence = _pairs(("2026-01-29", _purchase("5420", 120.5, ("4535", "4599"))))
    at = int(datetime(2026, 1, 29, tzinfo=UTC).timestamp() * 1000)
    assert evidence == {"5420": {"pairs": [{"legs": ["4535"], "offsets": ["4599"], "vouchers": 1, "lastAt": at, "lastSelfAssessedAt": at}]}}
    assert _findings(evidence) == {"5420": _finding(["4535", "4599"], 1, True)}

  def test_takes_a_leg_the_chart_numbered_itself_for_a_pair_only_where_it_reports_ruta_20_24(self) -> None:
    evidence = _pairs(("2026-08-10", _purchase("5460", 1000, ("4505", "4599"))))
    [pair] = evidence["5460"]["pairs"]
    assert (pair["legs"], pair["offsets"], pair["vouchers"]) == (["4505"], ["4599"], 1)
    assert _findings(evidence) == {}
    assert _findings(evidence, ["4505"]) == {"5460": _finding(["4505", "4599"], 1, True)}

  def test_is_no_evidence_where_the_leg_reports_elsewhere_or_nowhere(self) -> None:
    # An import (tullvärde on 4545, ruta 50), and an EU service whose leg is the group account 4500, which no box reads.
    evidence = _pairs(("2026-09-15", [("1930", -1000), ("4051", 1000), *IMPORT_BASIS]), ("2026-09-16", GROUP_LEG))
    assert set(evidence) == {"4051", "6540"}
    assert _findings(evidence) == {}

  def test_counts_only_the_pairs_whose_every_leg_reports_and_dates_the_file_by_those(self) -> None:
    evidence = _pairs(
      ("2026-01-10", _purchase("4051", 500, ("4515", "4598"))),
      ("2026-02-15", _purchase("4051", 800)),
      ("2026-09-15", [("1930", -1000), ("4051", 1000), *IMPORT_BASIS]),
      ("2026-09-20", [("1930", -900), ("4051", 900), ("4515", 600), ("4500", 300), ("4598", -900)]),
    )
    assert _findings(evidence)["4051"] == _finding(["4515", "4598"], 1, False)

  def test_takes_a_self_assessed_purchase_beside_a_pair_that_reports_nothing_for_the_accounts_own_basis(self) -> None:
    evidence = _pairs(
      # A BAS pair first, then the source moves the basis leg to the group account.
      ("2026-01-15", _purchase("6540", 400, ("4535", "4598"))),
      ("2026-06-10", GROUP_LEG),
      # 5460: the later voucher is an import, which is no reverse-charge purchase at all.
      ("2026-01-16", _purchase("5460", 400, ("4515", "4598"))),
      ("2026-09-15", [("1930", -1000), ("5460", 1000), *IMPORT_BASIS]),
    )
    assert _findings(evidence)["6540"] == _finding(["4535", "4598"], 1, False)
    assert _findings(evidence)["5460"] == _finding(["4515", "4598"], 1, True)

  def test_leaves_a_voucher_alone_that_books_only_the_legs(self) -> None:
    assert _pairs(("2026-09-30", [("4505", 300), ("4531", 200), ("4535", 100.25), ("4599", -600.25)])) == {}

  def test_is_no_evidence_where_a_leg_cannot_be_told_from_the_cost_or_the_legs_do_not_balance_the_offset(self) -> None:
    evidence = _pairs(
      ("2026-03-01", [("1930", -500), ("4500", 500), ("4545", 500), ("4598", -500)]),
      ("2026-03-02", [("1930", -300), ("5420", 200), ("4535", 200), ("4599", -100)]),
    )
    assert evidence == {}

  def test_counts_a_credit_note_like_the_purchase_it_reverses(self) -> None:
    lines = _purchase("5420", 120.5, ("4535", "4599"))
    evidence = _pairs(("2026-01-29", lines), ("2026-01-30", [(account, -amount) for account, amount in lines]))
    assert _findings(evidence)["5420"] == _finding(["4535", "4599"], 2, True)

  def test_says_whether_the_file_ends_on_the_pair_or_on_the_account_carrying_its_own_basis(self) -> None:
    evidence = _pairs(
      ("2026-01-17", _purchase("5420", 40)),
      ("2026-01-29", _purchase("5420", 120.5, ("4535", "4599"))),
      ("2026-04-22", _purchase("5420", 80)),
      ("2026-09-22", _purchase("5420", 200, ("4531", "4599"))),
      ("2026-02-28", _purchase("6540", 1000, ("4535", "4599"))),
      ("2026-03-31", _purchase("6540", 1000)),
      ("2026-07-31", _purchase("6540", 1200)),
    )
    assert _findings(evidence)["5420"] == _finding(["4531", "4535", "4599"], 2, True)
    assert _findings(evidence)["6540"] == _finding(["4535", "4599"], 1, False)

  def test_does_not_take_a_line_beside_a_purchase_booked_on_a_bas_basis_account_for_an_own_basis(self) -> None:
    evidence = _pairs(
      ("2026-01-29", _purchase("5420", 120.5, ("4535", "4599"))),
      # Later: a purchase on 4535 itself, with a fee on 5420 in the same voucher.
      ("2026-03-01", [("1930", -110), ("4535", 100), ("5420", 10), ("2645", 25), ("2614", -25)]),
    )
    assert _findings(evidence)["5420"] == _finding(["4535", "4599"], 1, True)

  def test_takes_no_account_outside_classes_4_6_nor_one_on_the_offset_side_for_a_cost(self) -> None:
    lines: Lines = [("2440", -4000), ("6550", 4000), ("4531", 4000), ("4599", -4000), ("2645", 1000), ("2614", -1000)]
    # A reclassification on the offset's side is not a purchase beside the pair.
    assert set(_pairs(("2026-01-05", [*lines, ("4010", -100), ("1930", 100)]))) == {"6550"}
