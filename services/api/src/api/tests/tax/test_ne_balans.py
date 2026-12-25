"""Port of src/lib/reports/ne-bilaga/__tests__/ne-balans.test.ts (7 cases, the it.each as one per period): the balansräkning
B1-B16 and the SRU field codes against the official tables."""

import json
import re
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from api.accounts.bas_data import BAS_REFERENCE
from api.tax import ne_bilaga
from api.tax.ne_bilaga.engine import NE_BALANCE_RANGES, NamedBalance, ne_balans_from_balances, ne_balans_ruta_for_account
from api.tax.ne_bilaga.sru_generator import NE_BALANS_FIELD_CODES, NE_SRU_FIELD_CODES, R12_FIELD_CODE, R13_FIELD_CODE, R14_FIELD_CODE

TABLES: dict[str, dict[str, Any]] = json.loads((Path(ne_bilaga.__file__).parent / "official_ne_fields.json").read_text())["tables"]

# The balansräkning column of BAS kopplingstabell NE_EJ_K1 (NE_EJ_K1-Intervall-231002, "Konton i BAS 2023"), transcribed with
# plain hyphens. B14 Skatteskulder lists no account ("Inget redovisas här").
OFFICIAL: dict[str, str] = {
  "B1": "10xx",
  "B2": "1100-1129, 1150-1179, 1190-1199",
  "B3": "113x, 114x, 118x, 1291",
  "B4": "1200-1290, 1292-1299",
  "B5": "13xx",
  "B6": "14xx",
  "B7": "15xx",
  "B8": "16xx-18xx",
  "B9": "19xx",
  "B10": "201x, 205x",
  "B11": "21xx",
  "B12": "22xx",
  "B13": "23xx, 241x, 248x",
  "B15": "2440-2449, 2460-2479",
  "B16": "2420-2439, 2450-2459, 2490-2499, 26xx-29xx",
}


def expand(spec: str) -> list[str]:
  """The account numbers of "16xx-18xx", "10xx", "113x", "1100-1129" or "1291"."""
  assert re.fullmatch(r"(\d{2}xx|\d{3}x|\d{4})(-(\d{2}xx|\d{4}))?", spec), f"unparsed spec {spec!r}"
  first, _, last = spec.partition("-")
  return [str(n) for n in range(int(first.replace("x", "0")), int((last or first).replace("x", "9")) + 1)]


def official_ruta() -> dict[str, str]:
  rutor: dict[str, str] = {}
  for ruta, specs in OFFICIAL.items():
    for account in (a for spec in specs.split(", ") for a in expand(spec)):
      assert account not in rutor, f"{account} listed twice"
      rutor[account] = ruta
  return rutor


class TestBalansrakningRangesAgainstTheKopplingstabell:
  def test_sends_every_bas_2026_class_1_2_account_where_the_table_does_and_no_other(self) -> None:
    accounts = [a["account_number"] for a in BAS_REFERENCE if a["account_number"][0] in "12"]
    assert len(accounts) > 300
    official = official_ruta()
    placed = [(n, ne_balans_ruta_for_account(n), official.get(n)) for n in accounts]
    assert [(n, got, want) for n, got, want in placed if got != want] == []

  def test_has_disjoint_sorted_ranges(self) -> None:
    assert all(following[0] > previous[1] for previous, following in pairwise(NE_BALANCE_RANGES))


class TestNeBalansFromBalances:
  def test_files_assets_debit_positive_liabilities_credit_positive_and_b10_as_the_difference(self) -> None:
    result = ne_balans_from_balances(
      {
        "1220": Decimal(60_000),  # Inventarier
        "1229": Decimal(-12_000),  # Ackumulerade avskrivningar
        "1510": Decimal("25000.75"),  # Kundfordringar
        "1630": Decimal(3_000),  # Skattekonto
        "1930": Decimal("81500.5"),  # Företagskonto
        "2010": Decimal(-100_000),  # Eget kapital: B10 is not summed
        "2013": Decimal(40_000),  # Egna uttag
        "2350": Decimal(-50_000),  # Lån
        "2440": Decimal(-9_000),  # Leverantörsskulder
        "2611": Decimal("-15000.25"),  # Utgående moms
        "3001": Decimal(-500_000),  # A result account: not on the balansräkning
      },
      {},
    )

    # B10 is 48 000 + 25 000 + 3 000 + 81 500 - (50 000 + 9 000 + 15 000).
    filed = {"B4": 48_000, "B7": 25_000, "B8": 3_000, "B9": 81_500, "B10": 83_500, "B13": 50_000, "B15": 9_000, "B16": 15_000}
    assert result.balans == {f"B{n}": filed.get(f"B{n}", 0) for n in range(1, 17)}
    assert [a["accountNumber"] for a in result.breakdown["B4"]["accounts"]] == ["1220", "1229"]
    assert result.breakdown["B10"]["accounts"] == []
    assert result.unmapped == []

  def test_names_a_balance_account_the_table_does_not_cover_and_leaves_it_inside_b10(self) -> None:
    result = ne_balans_from_balances({"1930": Decimal(10_000), "2510": Decimal(-2_000)}, {"2510": "Skatteskulder"})
    assert result.unmapped == [NamedBalance("2510", "Skatteskulder", Decimal(-2_000))]
    assert result.balans["B14"] == 0
    assert result.balans["B10"] == 10_000

  def test_takes_any_class_20_account_as_eget_kapital_the_aktiebolag_ones_an_imported_chart_carries_included(self) -> None:
    """Books imported from another system often carry the result on 2099 and earlier results on 2091; they are equity, so
    they are in B10 and not named."""
    result = ne_balans_from_balances(
      {"1930": Decimal(50_000), "2440": Decimal(-8_000), "2099": Decimal(-30_000), "2091": Decimal(-12_000), "2010": Decimal(0)}, {}
    )
    assert result.unmapped == []
    assert (result.balans["B9"], result.balans["B15"], result.balans["B10"]) == (50_000, 8_000, 42_000)


@pytest.mark.parametrize("period", TABLES)
def test_emits_only_codes_that_exist_in_skatteverkets_field_table_each_on_its_row(period: str) -> None:
  emitted = {**NE_BALANS_FIELD_CODES, **NE_SRU_FIELD_CODES, "R12": R12_FIELD_CODE, "R13": R13_FIELD_CODE, "R14": R14_FIELD_CODE}
  fields = TABLES[period]["fields"]
  assert {ruta: fields.get(code, {}).get("row") for ruta, code in emitted.items()} == {ruta: ruta for ruta in emitted}
