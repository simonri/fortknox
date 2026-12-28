"""Port of src/extensions/general/skatteverket/__tests__/vat-filed-amounts-parity.test.ts: one whole-krona rule for a
momsdeklaration, whichever way it is filed. The payload is pinned to reports' build_filed_amounts on every ruta, and the eSKD file,
the manual filing rows and the settlement verifikat of the same ledger to the payload."""

import math
import re
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.common.shared_types import VAT_RUTA_LABELS
from api.reports import service as reports_service
from api.reports import vat_declaration
from api.reports.vat_settlement import build_vat_settlement_proposal
from api.skatteverket.declaration_prep import VatPeriodInput, build_momsuppgift
from api.skatteverket.mappers import rutor_to_momsuppgift
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.skatteverket.doors import filed_amounts, rutor
from api.tests.skatteverket.world import World

FIELD_BY_RUTA = {
  "ruta05": "momspliktigForsaljning",
  "ruta06": "momspliktigaUttag",
  "ruta07": "vinstmarginal",
  "ruta08": "hyresInkomst",
  "ruta10": "momsForsaljningUtgaendeHog",
  "ruta11": "momsForsaljningUtgaendeMedel",
  "ruta12": "momsForsaljningUtgaendeLag",
  "ruta20": "inkopVarorEU",
  "ruta21": "inkopTjansterEU",
  "ruta22": "inkopTjansterUtanforEU",
  "ruta23": "inkopVarorSE",
  "ruta24": "inkopTjansterSE",
  "ruta30": "momsInkopUtgaendeHog",
  "ruta31": "momsInkopUtgaendeMedel",
  "ruta32": "momsInkopUtgaendeLag",
  "ruta35": "forsaljningVarorEU",
  "ruta36": "forsaljningVarorUtanforEU",
  "ruta37": "inkopVaror3pHandel",
  "ruta38": "forsaljningVaror3pHandel",
  "ruta39": "forsaljningTjansterEU",
  "ruta40": "ovrigForsaljningTjansterUtanforSE",
  "ruta41": "forsaljningBskKopareSE",
  "ruta42": "momsfriForsaljning",
  "ruta48": "ingaendeMomsAvdrag",
  "ruta49": "summaMoms",
  "ruta50": "import",
  "ruta60": "momsImportUtgaendeHog",
  "ruta61": "momsImportUtgaendeMedel",
  "ruta62": "momsImportUtgaendeLag",
}
"""Written out and not the mapper's table: a ruta wired to the wrong field must fail here even if that table agrees with itself."""

ESKD_TAG_BY_RUTA = {
  "ruta05": "ForsMomsEjAnnan",
  "ruta06": "UttagMoms",
  "ruta07": "UlagMargbesk",
  "ruta08": "HyrinkomstFriv",
  "ruta10": "MomsUtgHog",
  "ruta11": "MomsUtgMedel",
  "ruta12": "MomsUtgLag",
  "ruta20": "InkopVaruAnnatEg",
  "ruta21": "InkopTjanstAnnatEg",
  "ruta22": "InkopTjanstUtomEg",
  "ruta23": "InkopVaruSverige",
  "ruta24": "InkopTjanstSverige",
  "ruta30": "MomsInkopUtgHog",
  "ruta31": "MomsInkopUtgMedel",
  "ruta32": "MomsInkopUtgLag",
  "ruta35": "ForsVaruAnnatEg",
  "ruta36": "ForsVaruUtomEg",
  "ruta37": "InkopVaruMellan3p",
  "ruta38": "ForsVaruMellan3p",
  "ruta39": "ForsTjSkskAnnatEg",
  "ruta40": "ForsTjOvrUtomEg",
  "ruta41": "ForsKopareSkskSverige",
  "ruta42": "ForsOvrigt",
  "ruta48": "MomsIngAvdr",
  "ruta49": "MomsBetala",
  "ruta50": "MomsUlagImport",
  "ruta60": "MomsImportUtgHog",
  "ruta61": "MomsImportUtgMedel",
  "ruta62": "MomsImportUtgLag",
}

ALL_RUTOR = list(VAT_RUTA_LABELS)
BOXES = [ruta for ruta in ALL_RUTOR if ruta != "ruta49"]
OUTPUT_VAT = [FIELD_BY_RUTA[f"ruta{n}"] for n in (10, 11, 12, 30, 31, 32, 60, 61, 62)]


@pytest.fixture(autouse=True)
def reports_amounts(monkeypatch: pytest.MonkeyPatch) -> None:
  """reports' build_filed_amounts, its real port once that lands."""
  fake_if_stubbed(monkeypatch, reports_service, "build_filed_amounts", filed_amounts)


def rutor_with_ore(ore: str, sign: int = 1) -> dict[str, Decimal]:
  """Every ruta its own amount: a base that differs per box plus the given öre."""
  return {ruta: sign * (1000 + index * 37 + Decimal(ore)) for index, ruta in enumerate(ALL_RUTOR)}


def matching_payload(values: dict[str, Decimal]) -> dict[str, Any]:
  """The payload, once each of its fields is the amount filed (one left out is 0)."""
  payload = rutor_to_momsuppgift(values)
  amounts = reports_service.build_filed_amounts(values)["amounts"]
  assert {ruta: payload.get(FIELD_BY_RUTA[ruta], 0) for ruta in ALL_RUTOR} == {ruta: amounts[ruta] for ruta in ALL_RUTOR}
  return payload


class TestThePayload:
  def test_covers_every_ruta(self) -> None:
    """A ruta without a field would be filed in the eSKD file and silently missing here."""
    assert sorted(FIELD_BY_RUTA) == sorted(ALL_RUTOR)

  @pytest.mark.parametrize("ore", ["0.50", "0.51", "0.99", "0.49", "0"])
  def test_agrees_on_every_ruta(self, ore: str) -> None:
    matching_payload(rutor_with_ore(ore))

  def test_drops_the_ore_and_never_rounds_up(self) -> None:
    values = rutor_with_ore("0.50")
    payload = rutor_to_momsuppgift(values)
    assert {ruta: payload[FIELD_BY_RUTA[ruta]] for ruta in BOXES} == {ruta: math.floor(values[ruta]) for ruta in BOXES}

  @pytest.mark.parametrize("ore", ["0.51", "0.75", "0.99", "0.25"])
  def test_agrees_on_every_negative_ruta(self, ore: str) -> None:
    matching_payload(rutor_with_ore(ore, -1))

  def test_a_negative_ruta_does_not_gain_a_krona(self) -> None:
    """ "Öretal faller bort": -1 000,75 is filed as -1 000, where rounding and flooring both make it -1 001."""
    values = rutor_with_ore("0.75", -1)
    payload = rutor_to_momsuppgift(values)
    assert {ruta: payload[FIELD_BY_RUTA[ruta]] for ruta in BOXES} == {ruta: math.ceil(values[ruta]) for ruta in BOXES}

  def test_agrees_on_a_mixed_declaration(self) -> None:
    # Credit notes outweigh the 12 % sales.
    boxes = {
      "ruta05": "48211.50",
      "ruta10": "12052.88",
      "ruta11": "-340.61",
      "ruta21": "3190.67",
      "ruta30": "797.67",
      "ruta48": "9844.93",
      "ruta50": "1200.99",
      "ruta60": "300.25",
    }
    # 12 052 - 340 + 797 + 300 - 9 844, not the ledger's 2 965,26.
    assert matching_payload(rutor(**boxes, ruta49="2965.26")) == {
      "momspliktigForsaljning": 48211,
      "momsForsaljningUtgaendeHog": 12052,
      "momsForsaljningUtgaendeMedel": -340,
      "inkopTjansterEU": 3190,
      "momsInkopUtgaendeHog": 797,
      "ingaendeMomsAvdrag": 9844,
      "import": 1200,
      "momsImportUtgaendeHog": 300,
      "summaMoms": 2965,
    }

  @pytest.mark.parametrize(("ore", "sign"), [("0.50", 1), ("0.99", 1), ("0.75", -1)])
  def test_summa_moms_ties_to_the_fields_it_is_filed_with(self, ore: str, sign: int) -> None:
    """FK009."""
    values = rutor_with_ore(ore, sign)
    payload = rutor_to_momsuppgift(values)
    assert payload["summaMoms"] == sum(payload.get(field, 0) for field in OUTPUT_VAT) - payload["ingaendeMomsAvdrag"]
    assert payload["summaMoms"] == reports_service.build_filed_amounts(values)["net"]
    assert payload["summaMoms"] == int(payload["summaMoms"])

  def test_a_refund_is_the_net_of_the_truncated_rutor(self) -> None:
    payload = matching_payload(rutor(ruta21="2445.40", ruta30="611.35", ruta31="27.22", ruta48="1204.81", ruta49="-566.24"))
    # 611 + 27 - 1 204. Ruta 48 rounded up to 1 205 asked for 567 back.
    assert (payload["ingaendeMomsAvdrag"], payload["summaMoms"]) == (1204, -566)

  def test_an_empty_declaration_still_sends_summa_moms(self) -> None:
    assert rutor_to_momsuppgift(rutor()) == {"summaMoms": 0}

  def test_leaves_out_a_ruta_that_holds_only_ore(self) -> None:
    payload = rutor_to_momsuppgift(rutor(ruta10="0.75", ruta48="-0.60"))
    assert payload == {"summaMoms": 0}
    assert str(payload["summaMoms"]) == "0"


class Outputs:
  """One posted ledger of the third quarter of 2026 as each output files it."""

  @classmethod
  async def of(cls, world: World, *lines: tuple[str, str, str]) -> "Outputs":
    self, session, company_id = cls(), world.session, await world.company("5560000000")
    seeded = Seeded(world.user.id, UUID(company_id), await insert_fiscal_period(session, world.user.id, UUID(company_id)))
    gap = sum((Decimal(debit) - Decimal(credit) for _, debit, credit in lines), Decimal(0))
    bank = ("1930", str(max(-gap, Decimal(0))), str(max(gap, Decimal(0))))
    posted = [Line(*line) for line in (*lines, bank)]
    await insert_posted_journal_entry(session, seeded, voucher_number=1, lines=posted, entry_date=date(2026, 8, 15))
    self.momsuppgift = (await build_momsuppgift(session, company_id, VatPeriodInput("quarterly", 2026, 3))).momsuppgift
    self.rutor = (await vat_declaration.calculate_vat_declaration(session, company_id, "quarterly", 2026, 3))["rutor"]
    self.proposal = await build_vat_settlement_proposal(session, company_id, "quarterly", 2026, 3)
    self.eskd = reports_service.build_eskd_file(self.rutor, {"orgNumber": "5560000000", "periodEnd": "2026-09-30"})
    self.net_row = reports_service.build_manual_filing_rows(self.rutor)[-1]
    return self

  def tag(self, name: str) -> int:
    """The amount in the file; an empty ruta is left out of it, as its field is of the payload."""
    found = re.search(rf"<{name}>(-?\d+)</{name}>", self.eskd)
    return int(found[1]) if found else 0

  def settled(self, account: str) -> tuple[Decimal, Decimal] | None:
    return next(((line["debit_amount"], line["credit_amount"]) for line in self.proposal["lines"] if line["account_number"] == account), None)


@pytest.mark.asyncio
@pytest.mark.needs_stub("api.reports.vat_declaration.calculate_vat_declaration, build_vat_settlement_proposal, build_eskd_file, build_manual_filing_rows")
class TestOneLedgerFourOutputs:
  async def test_a_refund_asks_for_what_the_settlement_books_on_1650(self, world: World) -> None:
    out = await Outputs.of(
      world,
      ("4535", "2445.40", "0"),
      ("2614", "0", "611.35"),
      ("2624", "0", "27.22"),
      ("2641", "566.24", "0"),
      ("2645", "638.57", "0"),
    )
    assert out.momsuppgift["summaMoms"] == -566
    assert out.proposal["filed_net"] == -566
    assert out.settled("1650") == (566, 0)
    assert out.settled("2650") is None
    assert (out.tag("MomsBetala"), out.tag("MomsIngAvdr")) == (-566, out.momsuppgift["ingaendeMomsAvdrag"])
    assert (out.net_row["ruta"], out.net_row["label"], out.net_row["amount"]) == ("49", "Moms att återfå", 566)

  async def test_a_payment_draws_the_krona_credited_on_2650(self, world: World) -> None:
    """Rounded to the nearest krona this was 3 007, two above the settlement: the gap is not capped at one krona."""
    out = await Outputs.of(
      world,
      ("3001", "0", "48211.50"),
      ("2611", "0", "12052.88"),
      ("2614", "0", "797.67"),
      ("4535", "3190.67", "0"),
      ("2641", "9046.70", "0"),
      ("2645", "797.67", "0"),
    )
    # 12 052 + 797 - 9 844 (ruta 48 is 9 844,37).
    assert out.momsuppgift["summaMoms"] == 3005
    assert out.proposal["filed_net"] == 3005
    assert out.settled("2650") == (0, 3005)
    assert out.tag("MomsBetala") == 3005
    assert (out.net_row["ruta"], out.net_row["label"], out.net_row["amount"]) == ("49", "Moms att betala", 3005)

  async def test_the_eskd_file_carries_the_payloads_amounts_ruta_by_ruta(self, world: World) -> None:
    out = await Outputs.of(
      world,
      ("3001", "0", "48211.50"),
      ("2611", "0", "12052.88"),
      # Credit notes: a negative ruta 11.
      ("2621", "340.61", "0"),
      ("2614", "0", "797.67"),
      ("2615", "0", "300.25"),
      ("4535", "3190.67", "0"),
      ("4545", "1200.99", "0"),
      ("3108", "0", "7300.50"),
      ("3308", "0", "915.99"),
      ("2641", "8746.76", "0"),
      ("2645", "1097.92", "0"),
    )
    assert out.rutor["ruta11"] == Decimal("-340.61")
    assert {ruta: out.tag(ESKD_TAG_BY_RUTA[ruta]) for ruta in ALL_RUTOR} == {ruta: out.momsuppgift.get(FIELD_BY_RUTA[ruta], 0) for ruta in ALL_RUTOR}
    assert out.tag("MomsUtgMedel") == -340
