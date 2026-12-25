"""Port of src/lib/reports/__tests__/rc-basis-gaps.test.ts, over the company's own verifikat and kontoplan. The paged read the TS
fell back to without its RPC does not exist here (api.bookkeeping.entry_lines), so the cases comparing the two reads assert the one."""

from decimal import Decimal
from typing import Any

import pytest
from api.reports.rc_basis_gaps import find_rc_basis_gaps, rc_basis_counted_twice, rc_basis_reading, read_verifikat_rc_basis
from api.reports.vat_revenue_accounts import fetch_dynamic_vat_accounts
from api.tests.reports.conftest import Books

pytestmark = pytest.mark.asyncio

type Line = tuple[str, Any, Any]

EU_SERVICES = "reverse_charge_eu_services"


async def gaps_in(books: Books, month: int = 5) -> list[dict[str, Any]]:
  return await find_rc_basis_gaps(books.session, books.company_id, "monthly", 2026, month)


async def chart(books: Books, *rows: tuple[str, str, Any]) -> dict[str, Any]:
  """The company's kontoplan, resolved by the declaration's own loader."""
  for account, treatment, rate in rows:
    await books.momskod(account, treatment, rate)
  return dict(await fetch_dynamic_vat_accounts(books.session, books.company_id))


def rows(*lines: Line) -> list[dict[str, Any]]:
  return [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in lines]


class TestFindRcBasisGaps:
  async def test_covers_the_named_rakenskapsar_under_helarsmoms(self, books: Books) -> None:
    long_year = await books.insert("fiscal_periods", name="2024/25", period_start="2024-07-17", period_end="2025-12-31")
    entry = await books.verifikat("2024-08-01", ("2614", 0, 250), fiscal_period_id=long_year)
    await books.verifikat("2026-01-05", ("2614", 0, 250))
    gaps = await find_rc_basis_gaps(books.session, books.company_id, "yearly", 2025, 1, fiscal_period_id=long_year)
    assert [g["entryId"] for g in gaps] == [entry]

  async def test_reads_the_periods_own_bounds_and_posted_verifikat_only(self, books: Books) -> None:
    for day in ("2026-04-30", "2026-05-01", "2026-05-31", "2026-06-01"):
      await books.verifikat(day, ("2614", 0, 250))
    await books.verifikat("2026-05-10", ("2614", 0, 250), status="reversed")
    assert [g["entryDate"] for g in await gaps_in(books)] == ["2026-05-01", "2026-05-31"]

  async def test_flags_verifikat_whose_output_vat_lacks_a_matching_basis_pair(self, books: Books) -> None:
    entry = await books.verifikat("2026-05-20", ("2614", 0, "527.29"), description="Voucher 8")
    await books.verifikat("2026-05-20", ("2614", 0, 250), ("4535", 1000, 0))
    assert await gaps_in(books) == [
      {
        "entryId": entry,
        "voucherNumber": 1,
        "voucherSeries": "A",
        "entryDate": "2026-05-20",
        "description": "Voucher 8",
        "rcOutputAccount": "2614",
        "rcOutputAmount": Decimal("527.29"),
        "expectedBasisAmount": Decimal("2109.16"),
        "missingBasisAmount": Decimal("2109.16"),
        "rate": 0.25,
      }
    ]

  async def test_flags_a_basis_materially_short_with_what_it_lacks(self, books: Books) -> None:
    await books.verifikat("2026-05-20", ("2614", 0, 2500), ("4535", 4000, 0))
    (gap,) = await gaps_in(books)
    assert (gap["expectedBasisAmount"], gap["missingBasisAmount"]) == (10000, 6000)

  async def test_accepts_a_custom_basis_account_at_the_matching_rate(self, books: Books) -> None:
    await chart(books, ("4056", "reverse_charge_eu_goods", 0.25))
    await books.verifikat("2026-05-20", ("2614", 0, 250), ("4056", 1000, 0))
    assert await gaps_in(books) == []

  async def test_a_25_percent_basis_does_not_cover_12_percent_output_vat(self, books: Books) -> None:
    await books.verifikat("2026-05-20", ("2624", 0, 120), ("4535", 1000, 0))
    assert [g["rate"] for g in await gaps_in(books)] == [0.12]

  async def test_reports_only_what_a_cost_line_with_its_own_ruta_leaves(self, books: Books) -> None:
    """crm#1096: the row says what Korrigera adds, which is the shortfall."""
    await chart(books, ("4056", "reverse_charge_eu_goods", None))
    await books.verifikat("2026-05-20", ("2614", 0, 250), ("4056", 600, 0), ("6540", 400, 0), ("2645", 250, 0), ("1930", 0, 1000))
    assert [(g["expectedBasisAmount"], g["missingBasisAmount"]) for g in await gaps_in(books)] == [(1000, 400)]

  async def test_reads_each_momssats_of_a_verifikat_on_its_own(self, books: Books) -> None:
    await books.verifikat("2026-05-20", ("2614", 0, 250), ("2624", 0, 60), ("4515", 1000, 0))
    assert [(g["rcOutputAccount"], g["missingBasisAmount"]) for g in await gaps_in(books)] == [("2624", 500)]

  async def test_orders_by_series_as_locale_compare_does_then_by_number(self, books: Books) -> None:
    for series, number in (("B", 1), ("A", 9), ("a", 10), ("A", 2)):
      await books.verifikat("2026-05-20", ("2614", 0, 250), voucher_series=series, voucher_number=number)
    assert [(g["voucherSeries"], g["voucherNumber"]) for g in await gaps_in(books)] == [("a", 10), ("A", 2), ("A", 9), ("B", 1)]

  async def test_a_tie_on_the_voucher_goes_by_entry_id(self, books: Books) -> None:
    second = await books.insert("fiscal_periods", name="2027", period_start="2027-01-01", period_end="2027-12-31")
    ids = [
      await books.verifikat("2026-05-20", ("2614", 0, 100), voucher_number=3),
      await books.verifikat("2026-05-21", ("2634", 0, 200), voucher_number=3, fiscal_period_id=second),
    ]
    assert [g["entryId"] for g in await gaps_in(books)] == sorted(ids)


class TestTheMomsredovisning:
  """crm#1766: it clears 2614 into 2650 and is no purchase. A period whose reverse-charge credit notes outweigh its purchases leaves
  2614 in debit, so the settlement credits it, and that credit has no basis by design."""

  @staticmethod
  async def _october(books: Books, *, purchase: bool) -> str | None:
    await books.verifikat("2026-10-05", ("2614", 500, 0), ("4535", 0, 2000), ("2645", 0, 500), ("2440", 2000, 0))
    bought = await books.verifikat("2026-10-06", ("2614", 0, 250), ("6540", 1000, 0), ("2645", 250, 0), ("2440", 0, 1000)) if purchase else None
    await books.verifikat("2026-10-31", ("2614", 0, 250), ("2611", 1000, 0), ("2645", 250, 0), ("2650", 0, 1000), source_type="vat_settlement")
    return bought

  async def test_is_no_gap(self, books: Books) -> None:
    await self._october(books, purchase=False)
    assert await gaps_in(books, 10) == []

  async def test_a_purchase_without_basis_beside_it_still_is(self, books: Books) -> None:
    bought = await self._october(books, purchase=True)
    assert [(g["entryId"], g["rcOutputAccount"], g["missingBasisAmount"]) for g in await gaps_in(books, 10)] == [(bought, "2614", 1000)]


class TestReadVerifikatRcBasis:
  async def test_reads_the_basis_per_momssats_as_the_filing_gate_buckets_it(self, books: Books) -> None:
    accounts = await chart(books, ("6540", EU_SERVICES, 0.12), ("4056", "reverse_charge_eu_goods", None))
    read = read_verifikat_rc_basis(
      rows(
        ("2614", 0, 250),
        ("2624", 0, 60),
        ("4056", 600, 0),  # 25 %, its momskod's default sats
        ("4536", 100, 0),  # static BAS basis account, 12 %
        ("6540", 400, 0),  # configured at 12 %
        ("5410", 75, 0),  # ordinary cost account
        ("2645", 310, 0),
        ("2440", 0, 1175),
      ),
      accounts,
    )
    assert [tuple(rate.values()) for rate in read["rates"]] == [("2614", 0.25, 250, 1000, 600), ("2624", 0.12, 60, 500, 500), ("2634", 0.06, 0, 0, 0)]
    assert read["unratedAccounts"] == []

  async def test_names_an_account_whose_momskod_reports_the_boxes_at_no_sats(self, books: Books) -> None:
    accounts = await chart(books, ("4056", "reverse_charge_eu_goods", 0))
    assert rc_basis_reading("4056", accounts) == "unrated"
    read = read_verifikat_rc_basis(rows(("4056", 1000, 0), ("2645", 250, 0), ("2614", 0, 250), ("1930", 0, 1000)), accounts)
    assert (read["unratedAccounts"], read["rates"][0]["reportedBasisAmount"]) == (["4056"], 0)

  async def test_a_momskod_outside_the_boxes_is_no_basis_also_on_a_bas_basis_account(self, books: Books) -> None:
    accounts = await chart(books, ("4535", "import_goods", None), ("4512", "triangulation_eu_goods", None))
    assert [rc_basis_reading(account, accounts) for account in ("4535", "4512", "4536", "6540")] == [None, None, 0.12, None]


# A purchase of EU services, 1 000 kr: fiktiv moms 250 on 2614 (ruta 30) and 2645 (ruta 48), paid from the bank.
FIKTIV: tuple[Line, ...] = (("2645", 250, 0), ("2614", 0, 250))


def pair(account: str, amount: int) -> tuple[Line, ...]:
  return (account, amount, 0), ("4598", 0, amount)


OWN_RUTA = (("6541", EU_SERVICES, 0.25),)


class TestRcBasisCountedTwice:
  @pytest.mark.parametrize(
    ("configured", "lines", "own_ruta", "basis"),
    [
      pytest.param(OWN_RUTA, (("6541", 1000, 0), ("1930", 0, 1000), *pair("4535", 1000), *FIKTIV), ["6541"], ["4535"], id="own-ruta-account"),
      pytest.param((), (("4531", 1000, 0), ("2440", 0, 1000), *pair("4531", 1000), *FIKTIV), [], ["4531"], id="cost-on-a-bas-basis-account"),
      pytest.param(
        (("6541", EU_SERVICES, 0.12),), (("6541", 1000, 0), ("1930", 0, 1000), *pair("4535", 1000), *FIKTIV), ["6541"], ["4535"], id="another-sats"
      ),
    ],
  )
  async def test_flags_a_pair_beside(self, books: Books, configured: Any, lines: tuple[Line, ...], own_ruta: list[str], basis: list[str]) -> None:
    assert rc_basis_counted_twice(rows(*lines), await chart(books, *configured)) == {
      "own_ruta_accounts": own_ruta,
      "basis_accounts": basis,
      "reported_basis_amount": 2000,
      "expected_basis_amount": 1000,
    }

  @pytest.mark.parametrize(
    ("configured", "lines"),
    [
      pytest.param((), (("6540", 1000, 0), ("1930", 0, 1000), *pair("4535", 1000), *FIKTIV), id="an-ordinary-cost-account"),
      # Understated fiktiv moms and a 4598 credit balanced against the cost account itself.
      pytest.param(
        OWN_RUTA, (("6541", 1300, 0), ("1930", 0, 1000), ("4598", 0, 300), ("2645", 100, 0), ("2614", 0, 100)), id="no-basis-account-debited"
      ),
      pytest.param(OWN_RUTA, (("6541", 1000, 0), ("1930", 0, 1000), *FIKTIV), id="no-pair"),
      pytest.param(OWN_RUTA, (("6541", 600, 0), ("6540", 400, 0), ("1930", 0, 1000), *pair("4535", 400), *FIKTIV), id="two-purchases"),
      pytest.param(OWN_RUTA, (("6541", 1000, 0), ("1930", 0, 1000), *pair("4535", 1000)), id="no-fiktiv-moms"),
      pytest.param((), (("6540", 1000, 0), ("1930", 0, 1000), *pair("4535", 2000), *FIKTIV), id="the-pair-alone-overstates"),
    ],
  )
  async def test_leaves_alone(self, books: Books, configured: Any, lines: tuple[Line, ...]) -> None:
    assert rc_basis_counted_twice(rows(*lines), await chart(books, *configured)) is None
