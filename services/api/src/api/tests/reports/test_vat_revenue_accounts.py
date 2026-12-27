"""Port of src/lib/reports/__tests__/vat-revenue-accounts.test.ts: the momssats and the ruta an account of the chart has (#1912)."""

from typing import Any

import pytest
from api.reports.vat_revenue_accounts import classify_vat_accounts, fetch_dynamic_vat_accounts, resolve_effective_vat_rate, resolve_revenue_vat_box
from api.tests.reports.conftest import Books
from sqlalchemy import text

OUTPUT_2617 = "Utgående moms omvänd skattskyldighet varor och tjänster i Sverige, 25 %"
OUTPUT_2611 = "Utgående moms på försäljning inom Sverige, 25 %"


def row(number: str, name: str, *, rate: Any = None, treatment: str | None = None, box: str | None = None) -> dict[str, Any]:
  return {
    "account_number": number,
    "account_name": name,
    "account_class": int(number[0]),
    "default_vat_rate": rate,
    "default_vat_treatment": treatment,
    "vat_box": box,
  }


def without_class(account: dict[str, Any]) -> dict[str, Any]:
  return {key: value for key, value in account.items() if key not in ("account_class", "vat_box")}


@pytest.mark.parametrize(
  ("account", "rate"),
  [
    pytest.param(row("3041", "Försäljning tjänster 25 % moms", rate=0.06), 0.06, id="an explicit momssats wins over the name"),
    pytest.param(row("3050", "Försäljning", rate="0.12"), 0.12, id="a numeric string"),
    pytest.param(row("3050", "Försäljning", rate=0.06, treatment="standard_25"), 0.06, id="an explicit momssats wins over the momskod"),
    pytest.param(row("3050", "Försäljning", treatment="reduced_12"), 0.12, id="the momskod's rate"),
    pytest.param(row("3060", "Konsultarvode utland", treatment="export_goods"), 0, id="export"),
    pytest.param(row("3060", "Momsfri försäljning", treatment="exempt"), 0, id="exempt"),
    pytest.param(row("3200", "VMB", treatment="vmb"), None, id="vmb has no single Swedish sats"),
    pytest.param(row("3106", "OSS", treatment="oss"), None, id="nor has OSS"),
    pytest.param(row("3041", "Försäljning tjänster 25 % moms"), 0.25, id="inferred from number and name"),
    pytest.param(row("3042", "Försäljning tjänster 12 % moms"), 0.12, id="inferred at 12 %"),
    pytest.param(row("3105", "Försäljning varor till land utanför EU"), None, id="an unconfigured export account"),
    pytest.param(row("3051", "Försäljning tjänster"), None, id="a name without a rate"),
    pytest.param(row("4011", "Inköp varor 25 % moms"), None, id="never inferred for a purchase class"),
    pytest.param(row("4011", "Inköp varor", rate=0.25), 0.25, id="a purchase account's explicit momssats"),
    pytest.param(without_class(row("3041", "Försäljning tjänster 25 % moms")), 0.25, id="the class off the number"),
    pytest.param(without_class(row("5010", "Lokalhyra", treatment="reverse_charge_eu_services")), 0.25, id="a cost class off the number"),
  ],
)
def test_the_effective_momssats(account: dict[str, Any], rate: float | None) -> None:
  assert resolve_effective_vat_rate(account) == rate


@pytest.mark.parametrize(
  ("account", "box"),
  [
    pytest.param(row("3060", "Momsfri", treatment="exempt"), "42", id="exempt"),
    pytest.param(row("3060", "Konsult utland", treatment="export_services"), "40", id="services outside the EU"),
    pytest.param(row("3060", "Varor utanför EU", treatment="export_goods"), "36", id="goods outside the EU"),
    pytest.param(row("3060", "Varor EU", treatment="reverse_charge_eu_goods"), "35", id="EU goods"),
    pytest.param(row("3060", "Tjänster EU", treatment="reverse_charge_eu_services"), "39", id="EU services"),
    pytest.param(row("3060", "Standard", treatment="standard_25"), "05", id="standard"),
    pytest.param(row("3106", "OSS", treatment="oss"), None, id="OSS is declared outside the momsdeklaration"),
    pytest.param(row("3105", "Export", treatment="exempt"), "42", id="the momskod overrides the BAS box"),
    pytest.param(row("3105", "Export varor"), "36", id="3105"),
    pytest.param(row("3305", "Export tjänster"), "40", id="3305"),
    pytest.param(row("3108", "Varor EU"), "35", id="3108"),
    pytest.param(row("3109", "Trepartshandel"), "38", id="3109"),
    pytest.param(row("3308", "Tjänster EU"), "39", id="3308"),
    pytest.param(row("3004", "Momsfri försäljning"), "42", id="3004"),
    pytest.param(row("3001", "Försäljning 25 %"), "05", id="3001"),
    pytest.param(row("3050", "Försäljning"), None, id="neither classifies it"),
    pytest.param(row("3060", "Konsultarvode utland"), None, id="nor this one"),
  ],
)
def test_the_box_of_a_revenue_account(account: dict[str, Any], box: str | None) -> None:
  assert resolve_revenue_vat_box(account) == box


class TestDynamicVatAccounts:
  def test_the_precedence_of_the_rates(self) -> None:
    own = classify_vat_accounts(
      [
        row("3041", "Försäljning tjänster 25 % moms", rate=0.06),
        row("3042", "Försäljning tjänster 12 % moms"),
        row("3105", "Försäljning varor till land utanför EU"),
        row("3050", "Försäljning", treatment="standard_25"),
        row("4056", "Inköp tjänster EU", rate=0.12, treatment="reverse_charge_eu_services"),
        row("3051", "Försäljning tjänster"),
      ]
    )
    assert own["rateByAccount"] == {"3041": 0.06, "3042": 0.12, "3050": 0.25}
    assert own["rcBasisRateByAccount"] == {"4056": 0.12}
    assert own["explicitAccounts"] == {"3050", "4056"}
    assert own["mappingByAccount"]["3041"] == {"box": "ruta05", "side": "credit"}
    assert own["accounts"] == ["3041", "3042", "3050", "4056"]

  def test_static_ruta_05_accounts_stay_out_but_the_rate_of_3000_is_recorded(self) -> None:
    own = classify_vat_accounts([row("3000", "Försäljning inom Sverige", rate=0.25), row("3001", "Försäljning 25 %", rate=0.25)])
    assert (own["accounts"], own["staticRateByAccount"], own["rateByAccount"]) == ([], {"3000": 0.25}, {})

  def test_the_revenue_accounts_with_neither_momskod_nor_momssats(self) -> None:
    """#3387. A static BAS account without configuration is listed too; the declaration drops it."""
    unconfigured = {"3543": "Faktureringsavgift", "3540": "Faktureringsavgifter", "3001": "Försäljning inom Sverige"}
    own = classify_vat_accounts(
      [
        *(row(number, name) for number, name in unconfigured.items()),
        row("3011", "Försäljning tjänster inom Sverige, 25 % moms"),
        row("3544", "Avgift", rate=0.25),
        row("3545", "Avgift momsfri", rate=0),
        row("3546", "Avgift", treatment="exempt"),
        row("3547", "OSS-försäljning", treatment="oss"),
        row("4010", "Inköp varor"),
      ]
    )
    assert list(own["unconfiguredRevenueAccounts"].items()) == list(unconfigured.items())
    assert not unconfigured.keys() & {*own["mappingByAccount"], *own["accounts"]}

  def test_the_moms_accounts_without_a_momsruta_and_nothing_outside_2610_2649(self) -> None:
    own = classify_vat_accounts(
      [
        row("2617", OUTPUT_2617),
        row("2644", "Ingående moms omvänd skattskyldighet"),
        # A BAS 2026 account is listed too; the declaration drops it.
        row("2611", OUTPUT_2611),
        row("2637", "Utgående moms omvänd skattskyldighet, 6 %", box="32"),
        # No ruta reads these by law.
        row("2650", "Redovisningskonto för moms"),
        row("2651", "Redovisningskonto för moms (OSS)"),
        row("2660", "Särskilda punktskatter"),
        row("2670", "Utgående moms på försäljning inom EU, OSS"),
        row("2440", "Leverantörsskulder"),
      ]
    )
    listed = [("2617", OUTPUT_2617), ("2644", "Ingående moms omvänd skattskyldighet"), ("2611", OUTPUT_2611)]
    assert list(own["unconfiguredVatAccounts"].items()) == listed
    assert own["mappingByAccount"] == {"2637": {"box": "ruta32", "side": "credit"}}
    assert own["accounts"] == ["2637"]

  def test_an_overridden_vat_account_leaves_its_bas_box_for_its_own(self) -> None:
    """A Fortnox chart: EU purchases on 2615 (BAS says import), import on 2616 (BAS says VMB) and 2617, which BAS lacks."""
    own = classify_vat_accounts(
      [
        row("2615", "Utgående moms varuförvärv EU 25 %", box="30"),
        row("2616", "Utgående moms import av varor 25 %", box="60"),
        row("2617", "Utgående moms tjänster utanför EU 25 %", box="30"),
        row("2649", "Ingående moms blandad", box="48"),
      ]
    )
    assert own["explicitAccounts"] == {"2615", "2616", "2617", "2649"}
    assert own["mappingByAccount"] == {
      "2615": {"box": "ruta30", "side": "credit"},
      "2616": {"box": "ruta60", "side": "credit"},
      "2617": {"box": "ruta30", "side": "credit"},
      "2649": {"box": "ruta48", "side": "debit"},
    }
    assert own["accounts"] == ["2615", "2616", "2617", "2649"]
    assert (own["rateByAccount"], own["rcBasisRateByAccount"]) == ({}, {})

  def test_ignores_class_2_without_an_override_2650_and_invalid_values(self) -> None:
    own = classify_vat_accounts(
      [
        row("2615", "Utgående moms import 25 %"),
        row("2650", "Redovisningskonto för moms", box="48"),
        row("2440", "Leverantörsskulder", box="30"),
        row("2616", "Utgående moms VMB", box="49"),
        row("2618", "Vilande utgående moms", box="none"),
      ]
    )
    assert (own["explicitAccounts"], own["mappingByAccount"], own["accounts"]) == (set(), {}, [])

  @pytest.mark.asyncio
  async def test_reads_class_2_of_the_chart_alongside_the_classes_with_a_momskod(self, books: Books) -> None:
    await books.session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c"), {"c": books.company_id})
    for number, name in (("1930", "Företagskonto"), ("2617", OUTPUT_2617), ("3050", "Försäljning"), ("8999", "Årets resultat")):
      await books.insert_chart(number, name)
    for number in ("4056", "5010", "6540"):
      await books.momskod(number, "reverse_charge_eu_services", "0.12")
    own = await fetch_dynamic_vat_accounts(books.session, books.company_id)
    assert own["unconfiguredVatAccounts"] == {"2617": OUTPUT_2617}
    assert own["unconfiguredRevenueAccounts"] == {"3050": "Försäljning"}
    assert own["accounts"] == ["4056", "5010", "6540"]
    assert own["rcBasisRateByAccount"] == {"4056": 0.12, "5010": 0.12, "6540": 0.12}
