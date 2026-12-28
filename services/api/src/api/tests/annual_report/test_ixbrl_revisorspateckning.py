"""The revisorspåteckning (src/lib/bokslut/ixbrl/__tests__/revisorspateckning.test.ts)."""

import re
from typing import Any, get_args

import pytest
from api.annual_report.ixbrl.revisorspateckning import (
  AUDITOR_OPINION_DEFINITIONS,
  IxbrlRevisor,
  IxbrlRevisorspateckning,
  build_revisorspateckning,
  pateckning_datum,
  pateckning_lead,
  pateckning_mening,
  split_roster,
)
from api.annual_report.ixbrl.taxonomy.registry import get_registry
from api.annual_report.ixbrl.validate.rules import run_preflight_checks
from api.annual_report.workflow_schemas import AuditorOpinion
from api.tests.annual_report.ixbrl_inputs import Input, assert_well_formed, generate, make_input

TODAY = "2026-06-10"
FIRM = "Revisionsbyrån AB"
PROFILE = {"auditor_report_required": True, "auditor_firm_name": None, "auditor_opinion": None}


def revisor(**changes: Any) -> dict[str, Any]:
  # After the board's last signature (2026-02-21 in the fixture) and three weeks before the AGM (2026-03-15), ABL 9 kap. 28 §.
  return {"first_name": "Rita", "last_name": "Revisor", "titel": "Auktoriserad revisor", "huvudansvarig": None, "signed_date": "2026-02-21"} | changes


def with_pateckning(**changes: Any) -> Input:
  """The fixture with a standard påteckning, or one changed from it."""
  standard = {"required": True, "revisionsbolag": None, "opinion": "unmodified", "revisorer": [revisor()]}
  return make_input() | {"revisorspateckning": standard | changes}


class TestSplitRoster:
  def test_keeps_the_revisor_out_of_the_board_and_drops_declined_slots(self) -> None:
    board, revisorer = split_roster(
      [
        {"signer_name": "Karl Karlsson", "role": "Styrelseledamot", "signed_at": None, "status": "pending"},
        {"signer_name": "Rita Revisor", "role": "auktoriserad  revisor", "signed_at": None, "status": "pending"},
        {"signer_name": "Olle Ordförande", "role": "Styrelseordförande", "signed_at": None, "status": "declined"},
      ]
    )
    assert [row["signer_name"] for row in board] == ["Karl Karlsson"]
    assert [row["signer_name"] for row in revisorer] == ["Rita Revisor"]


class TestBuildRevisorspateckning:
  @pytest.mark.parametrize("required", [False, None])
  def test_is_none_when_no_revisionsberattelse_is_required_and_no_revisor_is_in_the_roster(self, required: bool | None) -> None:
    assert build_revisorspateckning([], PROFILE | {"auditor_report_required": required}) is None

  def test_keeps_a_required_pateckning_without_revisor_so_preflight_can_block_it(self) -> None:
    assert build_revisorspateckning([], PROFILE) == IxbrlRevisorspateckning(required=True, revisionsbolag=None, opinion=None, revisorer=[])

  def test_reads_the_date_in_stockholm_and_marks_the_huvudansvarig_revisor_only_with_a_firm(self) -> None:
    rows = [
      {"signer_name": "Rita Maria Revisor", "role": "Huvudansvarig revisor", "signed_at": "2026-02-23T23:30:00Z"},
      {"signer_name": "Sven Granskare", "role": "Auktoriserad revisor", "signed_at": None},
    ]
    with_firm = build_revisorspateckning(rows, PROFILE | {"auditor_firm_name": f"  {FIRM} ", "auditor_opinion": "modified"})
    assert with_firm == IxbrlRevisorspateckning(
      required=True,
      revisionsbolag=FIRM,
      opinion="modified",
      revisorer=[
        IxbrlRevisor("Rita Maria", "Revisor", "Huvudansvarig revisor", huvudansvarig=True, signed_date="2026-02-24"),
        IxbrlRevisor("Sven", "Granskare", "Auktoriserad revisor", huvudansvarig=False, signed_date=None),
      ],
    )
    without_firm = build_revisorspateckning(rows, PROFILE)
    assert without_firm is not None
    assert [revisor.huvudansvarig for revisor in without_firm.revisorer] == [None, None]


class TestThePateckningSentence:
  def test_speaks_for_one_revisor_or_several(self) -> None:
    """ABL 9 kap. 28 a §."""
    assert pateckning_lead(1) == "Min revisionsberättelse har lämnats"
    assert pateckning_lead(2) == "Vår revisionsberättelse har lämnats"
    # A revisionsbolag speaks as "vår", as in the official K3 example.
    assert pateckning_lead(1, True) == "Vår revisionsberättelse har lämnats"
    assert pateckning_mening("avstyrkt_rr", 1, True) == "Vi har i denna avstyrkt att resultaträkningen fastställs."
    assert pateckning_mening("avstyrkt_rr_br", 1) == "Jag har i denna avstyrkt att resultaträkningen och balansräkningen fastställs."
    assert pateckning_mening("varken_br", 2) == "Vi har i denna varken till- eller avstyrkt att balansräkningen fastställs."
    assert pateckning_mening("unmodified", 1) is None
    assert pateckning_mening(None, 1) is None

  def test_is_dated_when_every_revisor_has_given_it_with_the_latest_date(self) -> None:
    assert pateckning_datum(["2026-02-20", "2026-02-24"]) == "2026-02-24"
    assert pateckning_datum(["2026-02-20", None]) is None
    assert pateckning_datum([]) is None

  def test_maps_every_stored_opinion_and_every_member_exists_in_the_k2_registry(self) -> None:
    concepts = get_registry("k2-ab-2024-09-12").concepts
    opinions = get_args(AuditorOpinion.__value__)
    assert opinions
    for opinion in opinions:
      definition = AUDITOR_OPINION_DEFINITIONS[opinion]
      assert definition.member is None or definition.member in concepts
      assert bool(definition.member) == bool(definition.sentence)


class TestTheK2Document:
  def test_tags_the_standard_pateckning_date_and_the_revisor_tuple(self) -> None:
    xhtml = generate(with_pateckning())["xhtml"]
    assert_well_formed(xhtml)
    assert "<h3>Revisorspåteckning</h3>" in xhtml
    concept = "se-gen-base:RevisorspateckningRevisionsberattelseEnligtStandardutformning"
    assert f'Min revisionsberättelse har lämnats <ix:nonNumeric contextRef="period0" name="{concept}">2026-02-21</ix:nonNumeric>.' in xhtml
    assert 'name="se-gaap-ext:UnderskriftRevisorspateckningTuple"' in xhtml
    assert re.search(r'name="se-gen-base:UnderskriftHandlingTitel" tupleRef="UnderskriftRevisorspateckningTuple\d+" order="3\.0">Auktoriserad revisor<', xhtml)
    # No firm: neither the firm name nor the huvudansvarig flag is tagged.
    assert "ValtRevisionsbolagsnamn" not in xhtml
    assert "UnderskriftRevisorspateckningRevisorHuvudansvarig" not in xhtml
    # The board's tuples are unchanged: two signers.
    assert xhtml.count('name="se-gaap-ext:UnderskriftArsredovisningForetradareTuple"') == 2

  def test_tags_a_modified_revisionsberattelse_with_the_avstyrkt_sentence_the_firm_and_the_huvudansvarig_revisor(self) -> None:
    revisorer = [
      revisor(titel="Huvudansvarig revisor", huvudansvarig=True, signed_date="2026-02-24"),
      revisor(first_name="Sven", last_name="Granskare", huvudansvarig=False, signed_date="2026-02-23"),
    ]
    xhtml = generate(with_pateckning(revisionsbolag=FIRM, opinion="avstyrkt_br", revisorer=revisorer))["xhtml"]
    assert_well_formed(xhtml)
    assert "Vår revisionsberättelse har lämnats" in xhtml
    assert 'name="se-gen-base:RevisorspateckningRevisionsberattelseAvvikerStandardutformning">2026-02-24<' in xhtml
    assert "RevisorspateckningRevisionsberattelseEnligtStandardutformning" not in xhtml
    assert "Vi har i denna avstyrkt att balansräkningen fastställs." in xhtml
    assert "se-mem-base:RevisorspateckningMeningAvstyrktAttBalansrakningFaststallsMember" in xhtml
    assert f'name="se-cd-base:ValtRevisionsbolagsnamn">{FIRM}<' in xhtml
    flag = r'name="se-gen-base:UnderskriftRevisorspateckningRevisorHuvudansvarig" tupleRef="UnderskriftRevisorspateckningTuple\d+" order="4\.0">(\w+)<'
    assert re.findall(flag, xhtml) == ["true", "false"]

  def test_tags_nothing_for_an_unanswered_opinion_and_shows_a_placeholder_for_a_missing_date(self) -> None:
    xhtml = generate(with_pateckning(opinion=None, revisorer=[revisor(signed_date=None)]))["xhtml"]
    assert "Min revisionsberättelse har lämnats [datum saknas]." in xhtml
    assert "RevisorspateckningRevisionsberattelse" not in xhtml
    dated = generate(with_pateckning(opinion=None))["xhtml"]
    assert "Min revisionsberättelse har lämnats 2026-02-21." in dated
    assert "RevisorspateckningRevisionsberattelse" not in dated

  def test_emits_no_pateckning_for_a_company_without_revisor(self) -> None:
    assert "Revisorspåteckning" not in generate(make_input())["xhtml"]


def codes(**changes: Any) -> list[str]:
  return [f"{issue['code']}:{issue['severity']}" for issue in run_preflight_checks(with_pateckning(**changes), TODAY)["issues"]]


class TestPreflight:
  def test_passes_a_complete_standard_pateckning(self) -> None:
    assert run_preflight_checks(with_pateckning(), TODAY)["errors"] == []

  def test_blocks_a_required_revisionsberattelse_without_revisor_date_or_opinion(self) -> None:
    assert "ACC-REVISOR-MISSING:error" in codes(revisorer=[])
    assert "ACC-REVISOR-DATE:error" in codes(revisorer=[revisor(signed_date=None)])
    assert "ACC-REVISOR-OPINION:error" in codes(opinion=None)

  def test_blocks_a_revisionsbolag_without_huvudansvarig_revisor(self) -> None:
    assert "ACC-REVISOR-HUVUDANSVARIG:error" in codes(revisionsbolag=FIRM)
    huvudansvarig = revisor(titel="Huvudansvarig revisor", huvudansvarig=True)
    assert "ACC-REVISOR-HUVUDANSVARIG:error" not in codes(revisionsbolag=FIRM, revisorer=[huvudansvarig])

  def test_warns_about_the_order_of_dates_and_a_revisor_who_is_not_required(self) -> None:
    """The fixture's board signs 2026-02-20 and 2026-02-21, the AGM is 2026-03-15."""
    assert "ACC-REVISOR-ORDER:warn" in codes(revisorer=[revisor(signed_date="2026-02-20")])
    assert "ACC-REVISOR-AGM:warn" in codes(revisorer=[revisor(signed_date="2026-03-01")])
    assert "ACC-REVISOR-AGM:warn" not in codes()
    assert "ACC-REVISOR-NOT-REQUIRED:warn" in codes(required=False)
