"""Port of src/lib/providers/visma/__tests__/housework.test.ts and mapper-household-deduction.test.ts: a Visma invoice's RUT,
ROT or grön teknik deduction. The payloads follow CustomerInvoiceApi and CustomerInvoiceRowApi in Visma's published OpenAPI:
no live payload with a deduction has been seen."""

from decimal import Decimal
from typing import Any

import pytest
from api.common.js_error import UNDEFINED
from api.invoices.rot_rut_rules import GRON_TEKNIK_WORK_TYPES, ROT_WORK_TYPES, RUT_WORK_TYPES
from api.migration_providers.visma_housework import VISMA_GREEN_TECHNOLOGY_TYPES, VISMA_WORK_COST_TYPES, visma_green_technology_type, visma_work_type
from api.migration_providers.visma_mapper import map_visma_to_sales_invoice

# Visma's enums as CustomerInvoiceRowApi publishes them, written out so that a value the map drops or invents fails.
_WORK_COST_TYPE_ENUM = {
  "RotConstructionWork": 1,
  "RotElectricalWork": 2,
  "RotGlassSheetMetalWork": 3,
  "RotGroundWork": 4,
  "RotBrickWork": 5,
  "RotPaintDecorateWork": 6,
  "RotPlumbWork": 7,
  "RutCleanJobWork": 9,
  "RutCareClothTextile": 10,
  "RutSnowRemove": 12,
  "RutGarden": 13,
  "RutBabySitting": 14,
  "RutOtherCare": 15,
  "RutRemovalServices": 18,
  "RutITServices": 19,
  "RotHeatPump": 20,
  "RotHeatPump2": 21,
  "RutHomeAppliances": 22,
  "RotSolarHeatingSystem": 23,
  "RotWoodBoiler": 24,
  "RotFuelBoiler": 25,
  "RutLaundry": 26,
  "RutFurnishing": 27,
  "RutGoodsTransport": 28,
  "RutHomeSupervision": 29,
}
_GREEN_TECHNOLOGY_TYPE_ENUM = {"SolarCellInstallation": 1, "ElectricEnergyStorageInstallation": 2, "ElectricVehicleChargingPointInstallation": 3}


def _codes(work_types: Any) -> set[str]:
  return {work["code"] for work in work_types}


class TestVismaWorkCostTypes:
  def test_covers_every_work_cost_type_except_none_mapped_or_explicitly_null(self) -> None:
    assert sorted(VISMA_WORK_COST_TYPES) == sorted(_WORK_COST_TYPE_ENUM.values())

  def test_maps_rot_work_types_to_rot_codes_and_rut_work_types_to_rut_codes(self) -> None:
    rot, rut = _codes(ROT_WORK_TYPES), _codes(RUT_WORK_TYPES)
    for name, value in _WORK_COST_TYPE_ENUM.items():
      code = VISMA_WORK_COST_TYPES[value]
      assert code is None or code in (rot if name.startswith("Rot") else rut), f"{name} -> {code}"

  def test_leaves_the_heat_pump_solar_heating_and_boiler_types_unmapped(self) -> None:
    assert {value for value, code in VISMA_WORK_COST_TYPES.items() if code is None} == {20, 21, 23, 24, 25}


class TestVismaGreenTechnologyTypes:
  def test_covers_every_green_technology_type_except_none_with_a_gron_teknik_code(self) -> None:
    assert sorted(VISMA_GREEN_TECHNOLOGY_TYPES) == sorted(_GREEN_TECHNOLOGY_TYPE_ENUM.values())
    assert set(VISMA_GREEN_TECHNOLOGY_TYPES.values()) <= _codes(GRON_TEKNIK_WORK_TYPES)


class TestVismaWorkType:
  def test_returns_the_arbetstypskod_for_a_mapped_type(self) -> None:
    assert [visma_work_type(value) for value in (1, 9, 29)] == ["BYGG", "STAD", "TILLSYN"]

  def test_returns_null_for_a_type_without_a_skatteverket_element_and_for_an_unknown_value(self) -> None:
    assert visma_work_type(20) is None
    assert visma_work_type(99) is None

  def test_returns_undefined_for_none_and_for_an_absent_value(self) -> None:
    assert visma_work_type(0) is UNDEFINED
    assert visma_work_type(None) is UNDEFINED


class TestVismaGreenTechnologyType:
  def test_maps_the_three_installation_types(self) -> None:
    mapped = [visma_green_technology_type(value) for value in (1, 2, 3)]
    assert mapped == ["INSTALLATION_SOLCELLER", "INSTALLATION_LAGRING", "INSTALLATION_LADDPUNKT"]

  def test_returns_undefined_for_none_or_absent_and_null_for_an_unknown_value(self) -> None:
    assert visma_green_technology_type(0) is UNDEFINED
    assert visma_green_technology_type(None) is UNDEFINED
    assert visma_green_technology_type(4) is None


_RUT_ROWS = [
  {
    "LineNumber": 1,
    "Text": "Hemstädning",
    "Quantity": 4,
    "UnitPrice": 400,
    "AmountNoVat": 1600,
    "PercentVat": 0.25,
    "IsWorkCost": True,
    "WorkCostType": 9,
    "WorkHours": 4,
    "IsTextRow": False,
  },
  {
    "LineNumber": 2,
    "Text": "Städmaterial",
    "Quantity": 1,
    "UnitPrice": 400,
    "AmountNoVat": 400,
    "PercentVat": 0.25,
    "IsWorkCost": False,
    "WorkCostType": 0,
    "MaterialCosts": 400,
    "IsTextRow": False,
  },
  {"LineNumber": 3, "Text": "Utfört 2026-07-20", "IsTextRow": True, "IsWorkCost": True, "WorkCostType": 9},
]
_RUT = {
  "RotReducedInvoicingType": 2,
  "RotReducedInvoicingAmount": 1000,
  "Persons": [{"Id": "p1", "Ssn": "197001011234", "Amount": 1000}],
  "TaxDeductionStatus": 1,
  "Rows": _RUT_ROWS,
}


def _sales(**over: Any) -> dict[str, Any]:
  raw = {
    "Id": "s1",
    "InvoiceNumber": "10060",
    "InvoiceDate": "2026-07-24",
    "DueDate": "2026-08-10",
    "CurrencyCode": "SEK",
    "TotalAmount": 2500,
    "TotalVatAmount": 500,
    "InvoiceCustomerName": "Anna Andersson",
    "Rows": [],
  }
  return map_visma_to_sales_invoice(raw | over)


def _rut(*absent: str, **over: Any) -> dict[str, Any]:
  return _sales(**{key: value for key, value in (_RUT | over).items() if key not in absent})


def _work(dto: dict[str, Any]) -> list[Any]:
  return [line.get("householdWork") for line in dto["lines"]]


class TestRutInvoice:
  def test_carries_the_deduction_the_buyer_and_the_provider_state(self) -> None:
    assert _rut()["householdDeduction"] == {
      "kind": "rut",
      "amount": 1000,
      "buyers": [{"personnummer": "197001011234", "amount": 1000}],
      "providerState": "open",
    }

  def test_marks_the_work_row_with_stad_and_its_hours(self) -> None:
    assert _work(_rut())[0] == {"workType": "STAD", "providerWorkType": "9", "hours": 4}

  def test_leaves_the_material_row_and_the_text_row_without_household_work(self) -> None:
    assert _work(_rut())[1:] == [None, None]

  def test_leaves_the_rest_of_the_mapping_as_it_was(self) -> None:
    dto = _rut()
    assert dto["lines"][0]["lineExtensionAmount"]["value"] == 1600
    assert dto["legalMonetaryTotal"]["payableAmount"]["value"] == 2500
    assert len(dto["lines"]) == 3

  def test_reads_hours_and_material_on_a_work_row_when_both_are_stated(self) -> None:
    row = {"LineNumber": 1, "AmountNoVat": 1600, "IsWorkCost": True, "WorkCostType": 13, "WorkHours": 3.5, "MaterialCosts": 120}
    assert _work(_rut(Rows=[row])) == [{"workType": "TRADGARD", "providerWorkType": "13", "hours": Decimal("3.5"), "materialCost": 120}]

  def test_keeps_a_work_row_whose_type_has_no_skatteverket_element_with_a_null_work_type(self) -> None:
    row = {"LineNumber": 1, "AmountNoVat": 8000, "IsWorkCost": True, "WorkCostType": 20, "WorkHours": 6}
    assert _work(_rut(RotReducedInvoicingType=1, Rows=[row])) == [{"workType": None, "providerWorkType": "20", "hours": 6}]

  def test_gives_no_household_work_to_an_is_work_cost_row_with_work_cost_type_none(self) -> None:
    assert _work(_rut(Rows=[{"LineNumber": 1, "AmountNoVat": 1600, "IsWorkCost": True, "WorkCostType": 0}])) == [None]


class TestRotInvoice:
  def test_carries_the_lagenhet_the_forening_orgnr_and_the_property_type(self) -> None:
    dto = _sales(
      TotalAmount=50000,
      RotReducedInvoicingType=1,
      RotReducedInvoicingAmount=9000,
      RotReducedInvoicingPropertyName="1102",
      RotReducedInvoicingOrgNumber="769600-1234",
      RotPropertyType=1,
      Persons=[{"Id": "p1", "Ssn": "197001011234", "Amount": 4500}, {"Id": "p2", "Ssn": "197202022345", "Amount": 4500}],
      TaxDeductionStatus=2,
      Rows=[{"LineNumber": 1, "AmountNoVat": 30000, "IsWorkCost": True, "WorkCostType": 6, "WorkHours": 50}],
    )
    assert dto["householdDeduction"] == {
      "kind": "rot",
      "amount": 9000,
      "buyers": [{"personnummer": "197001011234", "amount": 4500}, {"personnummer": "197202022345", "amount": 4500}],
      "property": {"designation": "1102", "brfOrgNumber": "769600-1234", "type": "apartment"},
      "providerState": "requested",
    }
    assert _work(dto) == [{"workType": "MALNING", "providerWorkType": "6", "hours": 50}]

  def test_reads_rot_property_type_2_as_a_property_with_its_fastighetsbeteckning(self) -> None:
    dto = _sales(
      RotReducedInvoicingType=1,
      RotReducedInvoicingAmount=600,
      RotReducedInvoicingPropertyName="Uppsala Kåbo 1:23",
      RotPropertyType=2,
      Persons=[{"Id": "p1", "Ssn": "197001011234", "Amount": 600}],
    )
    assert dto["householdDeduction"]["property"] == {"designation": "Uppsala Kåbo 1:23", "type": "property"}


class TestGronTeknikInvoice:
  green = {
    "TotalAmount": 100000,
    "RotReducedInvoicingType": 0,
    "UsesGreenTechnology": True,
    "RotReducedInvoicingAmount": 15000,
    "RotReducedInvoicingPropertyName": "Uppsala Kåbo 1:23",
    "RotPropertyType": 2,
    "Persons": [{"Id": "p1", "Ssn": "197001011234", "Amount": 15000}],
    "Rows": [
      {"LineNumber": 1, "Text": "Solceller, installation", "AmountNoVat": 80000, "GreenTechnologyType": 1, "WorkHours": 24, "MaterialCosts": 50000},
      {"LineNumber": 2, "Text": "Frakt", "AmountNoVat": 2000, "GreenTechnologyType": 0},
      {"LineNumber": 3, "Text": "Anläggning 12 kW", "IsTextRow": True, "GreenTechnologyType": 1},
    ],
  }

  def test_reads_the_deduction_as_gron_teknik(self) -> None:
    assert _sales(**self.green)["householdDeduction"] == {
      "kind": "gron_teknik",
      "amount": 15000,
      "buyers": [{"personnummer": "197001011234", "amount": 15000}],
      "property": {"designation": "Uppsala Kåbo 1:23", "type": "property"},
    }

  def test_marks_the_installation_row_not_the_freight_row_or_the_text_row(self) -> None:
    installation = {"workType": "INSTALLATION_SOLCELLER", "providerWorkType": "1", "hours": 24, "materialCost": 50000}
    assert _work(_sales(**self.green)) == [installation, None, None]

  def test_ignores_green_technology_type_on_an_invoice_that_does_not_use_green_technology(self) -> None:
    assert _work(_sales(Rows=[{"LineNumber": 1, "AmountNoVat": 2000, "GreenTechnologyType": 1}])) == [None]


class TestInvoicesWithoutADeduction:
  def test_a_normal_invoice_has_no_household_deduction_and_no_household_work(self) -> None:
    row = {"LineNumber": 1, "AmountNoVat": 2000, "IsWorkCost": False, "WorkCostType": 0, "GreenTechnologyType": 0}
    dto = _sales(RotReducedInvoicingType=0, UsesGreenTechnology=False, Rows=[row])
    assert "householdDeduction" not in dto
    assert _work(dto) == [None]

  def test_a_payload_without_any_deduction_field_has_none_either(self) -> None:
    assert "householdDeduction" not in _sales()

  def test_a_deduction_that_resolves_to_0_is_no_deduction(self) -> None:
    assert "householdDeduction" not in _rut(RotReducedInvoicingAmount=0)

  # The credit note's deduction is kept positive in the second case, so that the amount is not what drops it.
  @pytest.mark.parametrize("deduction", [-1000, 1000])
  def test_a_credit_invoice_carries_no_deduction_and_no_work_rows(self, deduction: int) -> None:
    dto = _rut(IsCreditInvoice=True, TotalAmount=-2500, RotReducedInvoicingAmount=deduction)
    assert dto["invoiceTypeCode"] == "381"
    assert "householdDeduction" not in dto
    assert _work(dto) == [None, None, None]


class TestDeductionAmount:
  def test_falls_back_to_the_sum_of_the_buyers_shares_when_the_amount_is_absent(self) -> None:
    persons = [{"Id": "p1", "Ssn": "197001011234", "Amount": 600.1}, {"Id": "p2", "Ssn": "197202022345", "Amount": 400.2}]
    assert _rut("RotReducedInvoicingAmount", Persons=persons)["householdDeduction"]["amount"] == Decimal("1000.3")

  def test_takes_the_amount_over_the_buyers_shares_when_both_are_stated(self) -> None:
    dto = _rut(RotReducedInvoicingAmount=1000, Persons=[{"Id": "p1", "Ssn": "197001011234", "Amount": 999}])
    assert dto["householdDeduction"]["amount"] == 1000

  def test_has_no_deduction_when_neither_the_amount_nor_any_share_is_stated(self) -> None:
    assert "householdDeduction" not in _rut("RotReducedInvoicingAmount", Persons=[{"Id": "p1", "Ssn": "197001011234"}])

  def test_keeps_a_buyer_without_a_personnummer_as_the_share_alone(self) -> None:
    assert _rut(Persons=[{"Id": "p1", "Ssn": "", "Amount": 1000}])["householdDeduction"]["buyers"] == [{"amount": 1000}]


class TestTaxDeductionStatus:
  @pytest.mark.parametrize(("status", "state"), [(0, "open"), (1, "open"), (2, "requested"), (3, "rejected")])
  def test_reads_as(self, status: int, state: str) -> None:
    assert _rut(TaxDeductionStatus=status)["householdDeduction"]["providerState"] == state

  def test_leaves_provider_state_absent_when_the_field_is_absent(self) -> None:
    assert "providerState" not in _rut("TaxDeductionStatus")["householdDeduction"]
