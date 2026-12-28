"""What the import theater draws (port of src/lib/import/__tests__/theater-model.test.ts)."""

from decimal import Decimal
from typing import Any

import pytest
from api.sie.parser import parse_sie_file
from api.sie.theater_model import bucket_of_account, build_theater_model

ACCOUNTS = ['#KONTO 1930 "Företagskonto"', '#KONTO 3041 "Försäljning tjänster"', '#KONTO 4010 "Material"', '#KONTO 2641 "Ingående moms"']
HEAD = ["#FLAGGA 0", "#SIETYP 4", '#FNAMN "Nordvik Bygg AB"', "#ORGNR 5566778899", "#RAR 0 20260101 20261231", "#RAR -1 20250101 20251231", *ACCOUNTS]


def _voucher(number: int, description: str, account: str = "4010", amount: int = 100) -> list[str]:
  """A purchase with 25 % moms, paid from the bank."""
  net = Decimal(amount)
  return [
    f'#VER A {number} 20260115 "{description}"',
    "{",
    f"#TRANS {account} {{}} {net:.2f}",
    f"#TRANS 2641 {{}} {net * Decimal('0.25'):.2f}",
    f"#TRANS 1930 {{}} -{net * Decimal('1.25'):.2f}",
    "}",
  ]


def _model(*vouchers: list[str], accounts: tuple[str, ...] = ()) -> dict[str, Any]:
  return build_theater_model(parse_sie_file("\n".join([*HEAD, *accounts, *(line for voucher in vouchers for line in voucher)])))


@pytest.mark.parametrize(
  ("account", "bucket"),
  [("1930", "tillgangar"), ("2641", "skulder"), ("3041", "intakter"), ("4010", "kostnader"), ("7010", "kostnader"), ("8310", "kostnader")],
)
def test_an_account_is_drawn_in_the_bucket_of_its_class(account: str, bucket: str) -> None:
  assert bucket_of_account(account) == bucket


def test_weighs_the_accounts_by_postings_and_lists_the_years_oldest_first() -> None:
  model = _model(_voucher(1, "Byggmax"), _voucher(2, "Byggmax"), _voucher(3, "Ahlsell"))
  assert (model["companyName"], model["totalVouchers"]) == ("Nordvik Bygg AB", 3)
  assert [year["start"] for year in model["years"]] == ["2025-01-01", "2026-01-01"]
  assert {"number": "4010", "name": "Material", "bucket": "kostnader", "weight": 3} in model["accounts"]
  assert [bucket["id"] for bucket in model["buckets"]] == ["tillgangar", "skulder", "kostnader"]


def test_groups_the_counterparties_by_normalized_name_and_needs_two_sightings() -> None:
  model = _model(_voucher(1, "BYGGMAX AB"), _voucher(2, "Byggmax"), _voucher(3, "Engångsleverantören"))
  assert model["counterparties"] == [{"name": "Byggmax", "account": "4010", "weight": 2}]
  assert model["totalCounterparties"] == 1


def test_attaches_a_counterparty_to_the_counter_account_not_the_bank_leg() -> None:
  model = _model(_voucher(1, "Vasakronan", "5010", 18500), _voucher(2, "Vasakronan", "5010", 18500))
  assert model["counterparties"] == [{"name": "Vasakronan", "account": "5010", "weight": 2}]


def test_skips_the_bookkeepings_own_voucher_texts() -> None:
  texts = ["Lön juli", "Lön augusti", "Momsredovisning Q2", "Avskrivning inventarier", "Årets resultat"]
  # Each twice, so that only the text keeps it out.
  model = _model(*(_voucher(number, text) for number, text in enumerate([*texts, *texts], 1)))
  assert (model["counterparties"], model["totalCounterparties"]) == ([], 0)


def test_caps_the_accounts_and_the_counterparties() -> None:
  numbers = [str(5000 + index) for index in range(30)]
  vouchers = [_voucher(index * 3 + time + 1, f"Leverantör {index} AB", number) for index, number in enumerate(numbers) for time in range(3)]
  model = _model(*vouchers, accounts=tuple(f'#KONTO {number} "Konto {number}"' for number in numbers))
  assert (len(model["accounts"]), len(model["counterparties"]), model["totalCounterparties"]) == (14, 12, 30)
