"""Port of src/lib/salary/fora/__tests__/file.test.ts (14 cases): Fora's monthly file, checked against the shapes in
Fora's file specification v1.37 (section 4) and the scenarios of its appendix v2.0. Personnummer and org numbers are
Fora's own examples. The case of names in Swedish order is the port's own."""

from typing import Any

import pytest
from api.parties.collation import sv_key
from api.salary.fora.file import ForaEmployeeInput, build_fora_file, is_samordningsnummer
from api.tests.parity.salary.test_parity_salary_fora import NAMES_IN_SWEDISH_ORDER
from sqlalchemy.ext.asyncio import AsyncSession

KALLE = "195408012230"
FIA = "199812172386"
SAMORDNINGSNUMMER = "197801862397"


def employee(**overrides: Any) -> ForaEmployeeInput:
  return ForaEmployeeInput(
    **{
      "id": "emp-1",
      "personnummer": KALLE,
      "first_name": "Kalle",
      "last_name": "Hall",
      "address_line1": None,
      "postal_code": None,
      "city": None,
      "fok_id": "FOK306834",
      "fok_start_date": "2024-01-01",
      "employment_start": "2020-03-01",
      "employment_end": None,
      "pay": 30000,
      **overrides,
    }
  )


def build(*employees: ForaEmployeeInput, org_number: str = "556560-1712", name_key: Any = str) -> dict[str, Any]:
  return build_fora_file(org_number=org_number, year=2024, month=5, employees=employees, name_key=name_key)


def report(result: dict[str, Any]) -> dict[str, Any]:
  assert result["ok"], result
  return result["file"]["reports"][0]


def codes(found: list[dict[str, Any]]) -> list[str]:
  return [item["code"] for item in found]


class TestBuildForaFile:
  def test_reports_pay_and_the_current_code_for_every_coded_worker(self) -> None:
    """Appendix 3.1."""
    result = build(employee(), employee(id="emp-2", personnummer=FIA, first_name="Fia", last_name="Andersson", pay=55000))
    fia = {"employeeId": FIA, "firstName": "Fia", "lastName": "Andersson"}
    kalle = {"employeeId": KALLE, "firstName": "Kalle", "lastName": "Hall"}
    markup = {"employmentEndDate": None, "markups": [{"fokId": "FOK306834", "startDate": "20240101"}]}
    assert result["file"] == {
      "source": "Accounted",
      "reports": [
        {
          "refId": "202405",
          "organizationNumber": "5565601712",
          "employments": [{**fia, **markup}, {**kalle, **markup}],
          "payrolls": [{**fia, "payMonth": "202405", "payAmount": 55000}, {**kalle, "payMonth": "202405", "payAmount": 30000}],
        }
      ],
    }
    assert result["warnings"] == []
    assert [(p["employee_name"], p["pay_amount"]) for p in result["payrolls"]] == [("Fia Andersson", 55000), ("Kalle Hall", 30000)]

  def test_sends_whole_kronor_rounding_to_the_nearest_krona(self) -> None:
    result = build(employee(pay=31249.5), employee(id="emp-2", personnummer=FIA, pay=31249.49))
    assert sorted(p["payAmount"] for p in report(result)["payrolls"]) == [31249, 31250]

  def test_carries_the_end_date_with_the_final_pay_also_when_it_is_paid_after_the_last_day(self) -> None:
    """Appendix 1.1, 3.7."""
    sent = report(build(employee(employment_end="2024-04-30", pay=25000)))
    assert sent["employments"][0]["employmentEndDate"] == "20240430"
    assert sent["employments"][0]["markups"] == [{"fokId": "FOK306834", "startDate": "20240101"}]
    assert (sent["payrolls"][0]["payMonth"], sent["payrolls"][0]["payAmount"]) == ("202405", 25000)

  def test_reports_0_for_a_coded_worker_employed_in_the_month_with_no_payout(self) -> None:
    assert report(build(employee(pay=None)))["payrolls"][0]["payAmount"] == 0

  def test_leaves_out_a_worker_who_was_neither_employed_nor_paid_in_the_month(self) -> None:
    sent = report(build(employee(), employee(id="gone", personnummer=FIA, employment_end="2024-03-31", pay=None)))
    assert [p["employeeId"] for p in sent["payrolls"]] == [KALLE]
    assert len(sent["employments"]) == 1

  def test_leaves_out_pay_before_the_code_applies_and_says_so(self) -> None:
    result = build(employee(), employee(id="new", personnummer=FIA, first_name="Ny", fok_start_date="2024-06-01"))
    assert len(report(result)["payrolls"]) == 1
    [warning] = result["warnings"]
    assert (warning["code"], warning["employee_id"], warning["fok_start_date"]) == ("FORA_PAID_BEFORE_CODE_START", "new", "2024-06-01")

  def test_counts_a_code_starting_mid_month_as_active_for_that_month(self) -> None:
    assert report(build(employee(fok_start_date="2024-05-15")))["employments"][0]["markups"][0]["startDate"] == "20240515"

  def test_sends_0_for_a_negative_month_and_warns(self) -> None:
    result = build(employee(pay=-1200))
    assert report(result)["payrolls"][0]["payAmount"] == 0
    assert [(w["code"], w["pay_amount"]) for w in result["warnings"]] == [("FORA_NEGATIVE_PAY", -1200)]

  def test_adds_the_address_for_a_samordningsnummer_and_only_then(self) -> None:
    """Spec 4.1, footnote 3."""
    home = {"postal_code": "111 34", "city": "Stockholm"}
    sent = report(build(employee(address_line1="Storgatan 1", **home), employee(personnummer=SAMORDNINGSNUMMER, address_line1="Sveavägen 44", **home)))
    addresses = {e["employeeId"]: e.get("address") for e in sent["employments"]}
    assert addresses == {
      KALLE: None,
      SAMORDNINGSNUMMER: {"streetAddress": "Sveavägen 44", "postalCode": "11134", "city": "Stockholm", "countryCode": "SE"},
    }

  def test_refuses_a_samordningsnummer_without_a_complete_address(self) -> None:
    result = build(employee(id="samord", personnummer=SAMORDNINGSNUMMER, address_line1="Sveavägen 44", postal_code=None, city="Stockholm"))
    assert result["ok"] is False
    assert [(i["code"], i["employee_id"]) for i in result["issues"]] == [("FORA_ADDRESS_REQUIRED", "samord")]

  def test_refuses_without_an_organisation_number(self) -> None:
    result = build(employee(), org_number="")
    assert (result["ok"], codes(result["issues"])) == (False, ["FORA_ORG_NUMBER_MISSING"])

  def test_says_when_nobody_has_a_code_and_when_nobody_with_one_is_in_the_month(self) -> None:
    assert codes(build()["issues"]) == ["FORA_NO_CODED_EMPLOYEES"]
    assert codes(build(employee(employment_end="2023-12-31", pay=None))["issues"]) == ["FORA_NOTHING_IN_MONTH"]

  def test_clips_names_to_foras_40_characters(self) -> None:
    sent = report(build(employee(first_name="A" * 45)))
    assert len(sent["payrolls"][0]["firstName"]) == 40
    assert len(sent["employments"][0]["firstName"]) == 40

  @pytest.mark.asyncio
  async def test_lists_the_workers_in_swedish_name_order(self, session: AsyncSession) -> None:
    names = [("Bo", "Öberg"), ("Örjan", "ek"), ("Åke", "Ek"), ("Bo", "Ärlig"), ("Bo", "Åberg")]
    key = await sv_key([name for pair in names for name in pair], session)
    result = build(*(employee(first_name=first, last_name=last) for first, last in names), name_key=key)
    assert [p["employee_name"] for p in result["payrolls"]] == ["Örjan ek", "Åke Ek", "Bo Åberg", "Bo Ärlig", "Bo Öberg"]
    # The order the parity recording (made in Node) is replayed with.
    recorded = await sv_key(NAMES_IN_SWEDISH_ORDER, session)
    assert sorted(NAMES_IN_SWEDISH_ORDER, key=recorded) == NAMES_IN_SWEDISH_ORDER


class TestIsSamordningsnummer:
  def test_reads_the_day_plus_60(self) -> None:
    assert is_samordningsnummer(SAMORDNINGSNUMMER) is True
    assert is_samordningsnummer(KALLE) is False
