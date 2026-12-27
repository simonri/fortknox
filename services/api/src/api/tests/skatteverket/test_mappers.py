"""Port of src/extensions/general/skatteverket/__tests__/mappers.test.ts."""

from decimal import Decimal

import pytest
from api.common.shared_types import EntityType
from api.reports import service as reports_service
from api.skatteverket.format import VatPeriodType, format_redovisningsperiod
from api.skatteverket.mappers import rutor_to_momsuppgift
from api.skatteverket.service import format_redovisare
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.skatteverket.doors import filed_amounts, rutor


@pytest.fixture(autouse=True)
def reports_amounts(monkeypatch: pytest.MonkeyPatch) -> None:
  """reports' build_filed_amounts, its real port once that lands."""
  fake_if_stubbed(monkeypatch, reports_service, "build_filed_amounts", filed_amounts)


class TestRutorToMomsuppgift:
  def test_a_typical_enskild_firma_declaration(self) -> None:
    assert rutor_to_momsuppgift(rutor(ruta05=10000, ruta10=2500, ruta48=350, ruta49=2150)) == {
      "momspliktigForsaljning": 10000,
      "momsForsaljningUtgaendeHog": 2500,
      "ingaendeMomsAvdrag": 350,
      "summaMoms": 2150,
    }

  def test_leaves_out_every_zero_ruta(self) -> None:
    assert rutor_to_momsuppgift(rutor(ruta05=5000, ruta10=1250, ruta49=1250)) == {
      "momspliktigForsaljning": 5000,
      "momsForsaljningUtgaendeHog": 1250,
      "summaMoms": 1250,
    }

  def test_always_sends_summa_moms(self) -> None:
    assert rutor_to_momsuppgift(rutor()) == {"summaMoms": 0}

  def test_maps_reverse_charge(self) -> None:
    assert rutor_to_momsuppgift(rutor(ruta21=5000, ruta30=1250, ruta48=1250, ruta49=0)) == {
      "inkopTjansterEU": 5000,
      "momsInkopUtgaendeHog": 1250,
      "ingaendeMomsAvdrag": 1250,
      "summaMoms": 0,
    }

  def test_maps_eu_export_and_import(self) -> None:
    assert rutor_to_momsuppgift(rutor(ruta35=8000, ruta36=12000, ruta39=3000, ruta40=5000, ruta50=2000, ruta60=500, ruta49=500)) == {
      "forsaljningVarorEU": 8000,
      "forsaljningVarorUtanforEU": 12000,
      "forsaljningTjansterEU": 3000,
      "ovrigForsaljningTjansterUtanforSE": 5000,
      "import": 2000,
      "momsImportUtgaendeHog": 500,
      "summaMoms": 500,
    }

  def test_summa_moms_is_the_net_of_the_whole_krona_fields(self) -> None:
    """FK009: Skatteverket recomputes it from the fields, and the net of the öre figures (126,98) is another number."""
    output = {
      "ruta10": "100.49",
      "ruta11": "50.51",
      "ruta12": "25.49",
      "ruta30": "10.51",
      "ruta31": "5.49",
      "ruta32": "2.51",
      "ruta60": "7.49",
      "ruta61": "3.51",
      "ruta62": "1.49",
    }
    net = sum(map(Decimal, output.values())) - Decimal("80.51")
    assert net == Decimal("126.98")
    result = rutor_to_momsuppgift(rutor(**output, ruta48="80.51", ruta49=str(net)))
    assert result == {
      "momsForsaljningUtgaendeHog": 100,
      "momsForsaljningUtgaendeMedel": 50,
      "momsForsaljningUtgaendeLag": 25,
      "momsInkopUtgaendeHog": 10,
      "momsInkopUtgaendeMedel": 5,
      "momsInkopUtgaendeLag": 2,
      "momsImportUtgaendeHog": 7,
      "momsImportUtgaendeMedel": 3,
      "momsImportUtgaendeLag": 1,
      "ingaendeMomsAvdrag": 80,
      "summaMoms": 123,
    }
    assert isinstance(result["summaMoms"], int)

  def test_summa_moms_is_negative_for_a_refund(self) -> None:
    assert rutor_to_momsuppgift(rutor(ruta48=5000, ruta49=-5000))["summaMoms"] == -5000


class TestFormatRedovisare:
  @pytest.mark.parametrize(
    ("org_number", "entity_type", "redovisare"),
    [
      pytest.param("5020000013", "aktiebolag", "165020000013", id="aktiebolag"),
      pytest.param("502000-0013", "aktiebolag", "165020000013", id="aktiebolag with a hyphen"),
      pytest.param("8501011234", "enskild_firma", "198501011234", id="personnummer of the 1900s"),
      pytest.param("0501011234", "enskild_firma", "200501011234", id="personnummer of the 2000s"),
      pytest.param("165020000013", "aktiebolag", "165020000013", id="already 12 digits"),
    ],
  )
  def test_answers_the_12_digit_redovisare(self, org_number: str, entity_type: EntityType, redovisare: str) -> None:
    assert format_redovisare(org_number, entity_type) == redovisare

  def test_refuses_a_number_of_another_length(self) -> None:
    with pytest.raises(Exception, match="Ogiltigt organisationsnummer"):
      format_redovisare("12345", "aktiebolag")


class TestFormatRedovisningsperiod:
  @pytest.mark.parametrize(
    ("period_type", "periods"),
    [
      pytest.param("monthly", {1: "202501", 12: "202512"}, id="monthly"),
      pytest.param("quarterly", {1: "202503", 2: "202506", 3: "202509", 4: "202512"}, id="the quarter's last month"),
      pytest.param("yearly", {1: "202512"}, id="yearly is December"),
    ],
  )
  def test_answers_yyyymm(self, period_type: VatPeriodType, periods: dict[int, str]) -> None:
    assert {period: format_redovisningsperiod(period_type, 2025, period) for period in periods} == periods
