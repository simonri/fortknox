"""The K3 kapitel 38 facts a bostadsrättsförening states (src/lib/bokslut/brf/__tests__/chapter-38-disclosures.test.ts)."""

import re
from typing import Any

from api.annual_report.brf.chapter_38_disclosures import (
  BRF_DISCLOSURE_REQUIREMENTS,
  BrfChapter38Context,
  BrfChapter38Input,
  build_brf_forvaltningsberattelse_facts,
  energy_exclusion_statements,
  validate_brf_chapter_38,
)
from api.annual_report.brf.key_ratios import build_brf_key_ratio_table

CONTEXT: BrfChapter38Context = {"arets_resultat": 120_000, "nettoomsattning": 4_000_000}
LOSS: BrfChapter38Context = {**CONTEXT, "arets_resultat": -1}


def complete(**overrides: Any) -> BrfChapter38Input:
  stated: BrfChapter38Input = {
    "privatbostadsforetag": True,
    "markinnehav": "aganderatt",
    "tomtratt": None,
    "samfallighet": {"har_del": False, "forvaltar": None},
    "underhallsplan": {"aktuell": True, "teknisk_enligt_brl": True},
    "nyckeltal_ej_representativa": None,
    "energi_ej_i_arsavgift": {"varme": False, "el": True, "vatten": False},
    "forlust_finansiering": None,
    "nettoomsattning": [{"slag": "Årsavgifter bostäder", "belopp": 3_800_000}, {"slag": "Hyror lokaler", "belopp": 200_000}],
    "arsavgift_innehall": "Värme, vatten och bredband ingår i årsavgiften.",
  }
  return stated | overrides  # type: ignore[return-value]


def codes(stated: BrfChapter38Input, context: BrfChapter38Context = CONTEXT) -> list[str]:
  return [issue["code"] for issue in validate_brf_chapter_38(stated, context)]


def test_passes_a_complete_statement() -> None:
  assert codes(complete()) == []


def test_requires_every_38_2_statement_the_tomtratt_dates_and_what_a_samfallighet_manages() -> None:
  stated = complete(
    privatbostadsforetag=None,
    markinnehav="tomtratt",
    tomtratt={"tidigast_uppsagning": "2041-03-31", "avgaldsperiod_slut": None},
    samfallighet={"har_del": True, "forvaltar": " "},
    underhallsplan=None,
  )
  assert codes(stated) == [
    "BRF_PRIVATBOSTADSFORETAG_MISSING",
    "BRF_TOMTRATT_DATES_MISSING",
    "BRF_SAMFALLIGHET_FORVALTAR_MISSING",
    "BRF_UNDERHALLSPLAN_MISSING",
  ]


def test_requires_the_financing_statement_only_after_a_loss() -> None:
  assert codes(complete(), LOSS) == ["BRF_FORLUST_FINANSIERING_MISSING"]
  assert codes(complete(forlust_finansiering="Förlusten beror på planerat underhåll som finansieras med fonden."), LOSS) == []


def test_requires_the_nettoomsattning_specification_to_add_up_to_the_resultatrakning() -> None:
  assert codes(complete(), {**CONTEXT, "nettoomsattning": 4_000_001}) == ["BRF_NETTOOMSATTNING_DOES_NOT_TIE"]
  assert codes(complete(nettoomsattning=[], arsavgift_innehall=None)) == ["BRF_NETTOOMSATTNING_MISSING", "BRF_ARSAVGIFT_INNEHALL_MISSING"]


def test_lists_the_costs_the_arsavgift_does_not_include() -> None:
  assert energy_exclusion_statements(complete()) == ["el"]


def test_bundles_the_facts_with_the_key_ratio_table() -> None:
  facts = build_brf_forvaltningsberattelse_facts(complete(), build_brf_key_ratio_table([]), CONTEXT)
  assert facts.issues == []
  assert [issue["code"] for issue in facts.key_ratios["issues"]] == ["BRF_KEY_RATIOS_FEWER_THAN_FOUR_YEARS"]


def test_names_a_primary_source_for_every_requirement_each_id_once() -> None:
  assert len({requirement.id for requirement in BRF_DISCLOSURE_REQUIREMENTS}) == len(BRF_DISCLOSURE_REQUIREMENTS) == 13
  assert all(re.match("K3|ÅRL", requirement.source) for requirement in BRF_DISCLOSURE_REQUIREMENTS)
