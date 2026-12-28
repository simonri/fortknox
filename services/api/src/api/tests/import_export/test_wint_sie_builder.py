"""Port of src/lib/providers/wint/__tests__/sie-builder.test.ts. The cases that read the file back through our own parser wait
for it (needs_stub); what they say of the text itself is asserted here on the text."""

from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest
from api.migration_providers import wint_sie_builder
from api.migration_providers.wint_sie_builder import (
  WintSieAccount,
  WintSieDimension,
  WintSieFile,
  WintSieTransaction,
  WintSieVoucher,
  WintSieYear,
  account_deltas,
  build_wint_sie_file,
  derive_ib_by_year,
  map_wint_account_for_sie,
  map_wint_voucher_for_sie,
)
from api.sie import service as sie_service


def line(account: str, amount: int, **over: Any) -> WintSieTransaction:
  return WintSieTransaction(account, Decimal(amount), **over)


def voucher(*lines: WintSieTransaction, number: int = 1, day: str = "2026-02-15", text: str = "Testverifikat", **over: Any) -> WintSieVoucher:
  return WintSieVoucher(**{"series": "A", "number": number, "booking_date": day, "text": text, "transactions": lines, **over})


SALE = voucher(line("1510", 1250, text="Fordran"), line("2611", -250), line("3010", -1000), text="Kundfaktura 1007")
PAYMENT = voucher(line("1930", 1250), line("1510", -1250), number=2, day="2026-03-01", text='Inbetalning "1007"')
FILE = WintSieFile(
  company_name="Bolaget AB",
  org_number="556699-0011",
  program_version="1.0",
  generated_date="2026-08-06",
  year=WintSieYear(2026, "2026-01-01", "2026-12-31"),
  previous_year=WintSieYear(2025, "2025-01-01", "2025-12-31"),
  accounts=[
    WintSieAccount("1510", "Kundfordringar", "7251"),
    WintSieAccount("1930", "Företagskonto"),
    WintSieAccount("2611", "Utgående moms 25%"),
    WintSieAccount("3010", "Försäljning"),
  ],
  vouchers=[SALE, PAYMENT],
  ib_by_account={"1930": Decimal(50000)},
)


async def rendered(**over: Any) -> list[str]:
  content = await build_wint_sie_file(replace(FILE, **over))
  assert content.endswith("\r\n")
  return content.split("\r\n")


@pytest.mark.asyncio
class TestBuild:
  async def test_writes_the_whole_file(self) -> None:
    assert await rendered() == [
      "#FLAGGA 0",
      '#PROGRAM "Accounted" "1.0"',
      "#FORMAT PC8",
      "#GEN 20260806",
      "#SIETYP 4",
      "#ORGNR 556699-0011",
      '#FNAMN "Bolaget AB"',
      "#RAR 0 20260101 20261231",
      "#RAR -1 20250101 20251231",
      "#KPTYP EUBAS97",
      '#KONTO 1510 "Kundfordringar"',
      "#SRU 1510 7251",
      '#KONTO 1930 "Företagskonto"',
      '#KONTO 2611 "Utgående moms 25%"',
      '#KONTO 3010 "Försäljning"',
      # 1510 went up and down to zero, so it has no balances; 2611 opened at none and closes at one.
      "#IB 0 1930 50000.00",
      "#UB 0 1930 51250.00",
      "#IB 0 2611 0.00",
      "#UB 0 2611 -250.00",
      "#RES 0 3010 -1000.00",
      '#VER "A" 1 20260215 "Kundfaktura 1007"',
      "{",
      '   #TRANS 1510 {} 1250.00 20260215 "Fordran"',
      "   #TRANS 2611 {} -250.00",
      "   #TRANS 3010 {} -1000.00",
      "}",
      '#VER "A" 2 20260301 "Inbetalning \\"1007\\""',
      "{",
      "   #TRANS 1930 {} 1250.00",
      "   #TRANS 1510 {} -1250.00",
      "}",
      "",
    ]

  @pytest.mark.needs_stub("api.sie.service.parse_sie_file")
  async def test_our_own_parser_accepts_it(self) -> None:
    parsed = sie_service.parse_sie_file(await build_wint_sie_file(FILE))
    header = parsed["header"]
    assert (header["sieType"], header["companyName"], header["orgNumber"]) == (4, "Bolaget AB", "556699-0011")
    assert [ver["number"] for ver in parsed["vouchers"]] == [1, 2]
    assert [sum(row["amount"] for row in ver["lines"]) for ver in parsed["vouchers"]] == [0, 0]
    assert parsed["vouchers"][1]["description"] == 'Inbetalning "1007"'
    assert [account["number"] for account in parsed["accounts"]] == ["1510", "1930", "2611", "3010"]
    assert sie_service.validate_sie_file(parsed)["errors"] == []

  async def test_leaves_deleted_vouchers_out_and_says_so(self) -> None:
    deleted = voucher(line("1930", 1), line("1510", -1), number=3, deleted=True)
    lines = await rendered(vouchers=[SALE, deleted, voucher(number=4)])
    assert [text for text in lines if text.startswith("#VER")] == ['#VER "A" 1 20260215 "Kundfaktura 1007"']
    assert '#PROSA "1 verifikat exkluderade (raderade i källsystemet WINT): A-3"' in lines
    assert not any(text.startswith("#PROSA") for text in await rendered())

  async def test_refuses_a_line_without_an_account(self) -> None:
    with pytest.raises(ValueError, match=r"A-9.*without an account number"):
      await rendered(vouchers=[voucher(line("", 100), line("1930", -100), number=9)])

  async def test_refuses_a_voucher_without_a_booking_date(self) -> None:
    with pytest.raises(ValueError, match=r"A-9.*no booking date"):
      await rendered(vouchers=[voucher(line("3010", -100), line("1930", 100), number=9, day="")])

  async def test_orders_the_vouchers_within_their_series(self) -> None:
    assert await rendered(vouchers=[PAYMENT, SALE]) == await rendered()

  async def test_orders_other_series_names_as_swedish_does(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def swedish(values: Any) -> Any:
      assert set(values) == {"Å", "Ä"}
      return ["Å", "Ä"].index

    monkeypatch.setattr(wint_sie_builder, "sv_key", swedish)
    lines = await rendered(vouchers=[replace(SALE, series="Ä"), replace(PAYMENT, series="Å")])
    assert [text[:8] for text in lines if text.startswith("#VER")] == ['#VER "Å"', '#VER "Ä"']

  async def test_writes_the_dimensions_with_a_reserved_number(self) -> None:
    tags = (WintSieDimension("Project", "P01", "Projekt Alpha"), WintSieDimension("Tag", "ignoreme", "Tag"))
    lines = await rendered(vouchers=[voucher(line("3010", -100, dimensions=tags), line("1510", 100))])
    assert {'#DIM 6 "Projekt"', '#OBJEKT 6 "P01" "Projekt Alpha"', '   #TRANS 3010 {6 "P01"} -100.00'} <= set(lines)
    assert not any("ignoreme" in text for text in lines)


class TestOpeningBalances:
  def test_walks_back_from_the_year_wint_states_them_for(self) -> None:
    closing = voucher(line("8999", 1000), line("2099", -1000), number=2, day="2025-12-31", text="Årets resultat")
    of_2025 = [voucher(line("1930", 1000), line("3010", -1000), day="2025-06-01"), closing]
    by_year = derive_ib_by_year(2026, {"1930": Decimal(51000), "2099": Decimal(-1000)}, {2025: of_2025}, [2025, 2026])
    # 2099 was built by the closing itself, and result accounts have no opening balance.
    assert by_year[2025] == {"1930": 50000}
    assert by_year[2026]["1930"] == 51000

  def test_walks_forward_past_that_year(self) -> None:
    assert derive_ib_by_year(2025, {"1930": Decimal(100)}, {2025: [SALE, PAYMENT]}, [2026])[2026] == {"1930": 1350, "2611": -250}

  def test_stops_at_a_year_without_vouchers(self) -> None:
    assert list(derive_ib_by_year(2026, {"1930": Decimal(100)}, {}, [2024, 2025, 2026])) == [2026]


class TestRawPayloads:
  def test_reads_a_voucher(self) -> None:
    raw = {
      "SeriesShortName": "A",
      "Number": 17,
      "BookingDate": "2026-02-15T00:00:00",
      "Text": "Verifikat",
      "Deleted": False,
      "Transactions": [
        {"AccountNumber": 1930, "Amount": 100.005, "Text": "Bank", "BookingDate": "2026-02-15T00:00:00", "Dimensions": []},
        {"AccountNumber": 3010, "Amount": -100.005},
      ],
    }
    read = map_wint_voucher_for_sie(raw)
    assert (read.number, read.booking_date, read.deleted) == (17, "2026-02-15", False)
    assert read.transactions == (
      WintSieTransaction("1930", Decimal("100.01"), "Bank", "2026-02-15"),
      WintSieTransaction("3010", Decimal("-100.00")),
    )

  def test_reads_an_account(self) -> None:
    raw = {"Number": 1930, "Name": "Företagskonto", "SRU": 7281, "Ib": 50000}
    assert map_wint_account_for_sie(raw) == WintSieAccount("1930", "Företagskonto", "7281", Decimal(50000))

  def test_nets_the_movements_without_the_deleted_vouchers(self) -> None:
    deltas = account_deltas([SALE, PAYMENT, voucher(line("1930", 9999), deleted=True)])
    assert deltas == {"1510": 0, "2611": -250, "3010": -1000, "1930": 1250}
