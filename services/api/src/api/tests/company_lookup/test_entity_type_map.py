"""Registry legal forms to entity types (port of src/lib/company-lookup/__tests__/entity-type-map.test.ts)."""

from collections.abc import Callable
from typing import Any

import pytest
from api.companies.forms import PlannedLegalForm
from api.company_lookup.entity_type_map import map_entity_type, map_planned_legal_form, map_setup_entity_type, planned_legal_form_of_snapshot
from api.settings import settings


def code(planned: PlannedLegalForm | None) -> str | None:
  return planned.code if planned else None


class TestMapEntityType:
  def test_maps_the_exact_ab_codes_and_labels_to_aktiebolag(self) -> None:
    # A publikt aktiebolag follows the same K2/K3 regime; the last one is whitespace tolerance.
    for value in ("AB", "ab", "Aktiebolag", "Publikt aktiebolag", "  Aktiebolag  "):
      assert map_entity_type(value) == "aktiebolag", value

  def test_maps_the_exact_ef_codes_and_labels_to_enskild_firma(self) -> None:
    for value in ("EF", "ef", "Enskild firma", "Enskild näringsidkare"):
      assert map_entity_type(value) == "enskild_firma", value

  def test_returns_none_for_unsupported_entity_types(self) -> None:
    for value in ("HB", "Handelsbolag", "KB", "Kommanditbolag", "Stiftelse"):
      assert map_entity_type(value) is None, value

  def test_does_not_false_match_strings_that_merely_contain_enskild_or_aktiebolag(self) -> None:
    # A substring match would provision these with K1/kontantmetoden defaults (ML/BFL risk). Bank- and försäkringsaktiebolag follow FFFS,
    # not K2/K3: no one-click provision.
    for value in ("Enskild stiftelse", "Enskild näringsverksamhet utan firma", "Försäkringsaktiebolag", "Bankaktiebolag"):
      assert map_entity_type(value) is None, value

  def test_returns_none_for_empty_or_missing_input(self) -> None:
    assert map_entity_type("") is None
    assert map_entity_type(None) is None


@pytest.fixture
def flags(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
  def stub(**values: str) -> None:
    for name, value in values.items():
      monkeypatch.setattr(settings, f"{name}_ENABLED", value)

  return stub


class TestMapSetupEntityType:
  """Only creatable forms are prefilled."""

  def test_maps_ideell_forening_only_when_the_creation_flag_is_on(self, flags: Callable[..., None]) -> None:
    flags(IDEELL_FORENING="", EKONOMISK_FORENING="")
    assert map_setup_entity_type("Ideell förening") is None
    assert map_setup_entity_type("Aktiebolag") == "aktiebolag"
    flags(IDEELL_FORENING="true")
    assert map_setup_entity_type("Ideell förening") == "ideell_forening"

  def test_maps_bostadsrattsforening_only_when_the_creation_flag_is_on_never_as_an_ekonomisk_forening(self, flags: Callable[..., None]) -> None:
    flags(BOSTADSRATTSFORENING="", EKONOMISK_FORENING="true")
    assert map_entity_type("Bostadsrättsförening") == "bostadsrattsforening"
    assert map_entity_type("BRF") == "bostadsrattsforening"
    assert map_setup_entity_type("Bostadsrättsförening") is None
    flags(BOSTADSRATTSFORENING="true")
    assert map_setup_entity_type("Bostadsrättsförening") == "bostadsrattsforening"

  def test_maps_ekonomisk_forening_only_when_the_creation_flag_is_on(self, flags: Callable[..., None]) -> None:
    flags(EKONOMISK_FORENING="")
    assert map_setup_entity_type("Ekonomisk förening") is None
    flags(EKONOMISK_FORENING="true")
    assert map_setup_entity_type("Ekonomisk förening") == "ekonomisk_forening"


class TestMapPlannedLegalForm:
  """The scoped-but-not-creatable forms."""

  def test_maps_the_registry_spellings_to_the_planned_form_and_its_label(self) -> None:
    planned = map_planned_legal_form("Samfällighetsförening")
    assert planned is not None
    assert (planned.code, planned.label) == ("samfallighetsforening", "Samfällighetsförening")
    # A shipped form is never planned: behind its flag the journey stops on it through map_setup_entity_type instead.
    for value in ("Ekonomisk förening", "Bostadsrättsförening", "BRF"):
      assert map_planned_legal_form(value) is None, value
    assert code(map_planned_legal_form("Stiftelse")) == "stiftelse"
    assert code(map_planned_legal_form("Annan stiftelse")) == "stiftelse"

  def test_stops_a_handelsbolag_or_kommanditbolag_instead_of_offering_the_aktiebolag_chart(self) -> None:
    # PH 207.
    handelsbolag, kommanditbolag = map_planned_legal_form("Handelsbolag"), map_planned_legal_form("Kommanditbolag")
    assert handelsbolag is not None
    assert kommanditbolag is not None
    assert (handelsbolag.code, handelsbolag.label) == ("handelsbolag", "Handelsbolag")
    assert (kommanditbolag.code, kommanditbolag.label) == ("kommanditbolag", "Kommanditbolag")
    assert code(map_planned_legal_form("HB")) == "handelsbolag"
    assert code(map_planned_legal_form("KB")) == "kommanditbolag"
    # SCB legal form 31 is one code for both.
    assert code(map_planned_legal_form("Handelsbolag eller kommanditbolag")) == "handelsbolag"
    assert map_entity_type("Kommanditbolag") is None

  def test_never_maps_a_creatable_form_an_unrelated_form_or_a_loose_substring(self) -> None:
    for value in ("Aktiebolag", "Ideell förening", "Registrerat trossamfund", "Enskild stiftelse", "", None):
      assert map_planned_legal_form(value) is None, value


class TestIdeellForening:
  """Issue #2072."""

  def test_maps_the_registry_spelling_of_ideell_forening(self) -> None:
    assert map_entity_type("Ideell förening") == "ideell_forening"
    assert map_entity_type("ideell forening") == "ideell_forening"

  def test_does_not_map_other_foreningar_or_stiftelser(self) -> None:
    assert map_entity_type("Bostadsrättsförening") != "ideell_forening"
    assert map_entity_type("Registrerat trossamfund") is None
    assert map_entity_type("Stiftelse") is None


class TestEkonomiskForening:
  def test_maps_only_the_registry_spellings_of_ekonomisk_forening(self) -> None:
    for value in ("Ekonomisk förening", "ekonomisk forening", "Ekonomiska föreningar"):
      assert map_entity_type(value) == "ekonomisk_forening", value

  def test_does_not_map_specially_regulated_or_adjacent_association_forms(self) -> None:
    assert map_entity_type("Bostadsrättsförening") != "ekonomisk_forening"
    assert map_entity_type("Kooperativ hyresrättsförening") is None
    assert map_entity_type("Sambruksförening") is None


class TestPlannedLegalFormOfSnapshot:
  """The registry form a company set up as another form carries (PH 237)."""

  def test_reads_the_snapshots_legal_entity_type_through_map_planned_legal_form(self) -> None:
    planned = planned_legal_form_of_snapshot({"legalEntityType": "Kommanditbolag", "registration": {"vat": True}})
    assert planned is not None
    assert (planned.code, planned.label) == ("kommanditbolag", "Kommanditbolag")
    assert code(planned_legal_form_of_snapshot({"legalEntityType": "Handelsbolag"})) == "handelsbolag"

  def test_is_none_for_a_supported_form_and_a_missing_or_malformed_snapshot(self) -> None:
    snapshots: list[Any] = [
      {"legalEntityType": "Aktiebolag"},
      {"legalEntityType": "Enskild näringsidkare"},
      {"legalEntityType": 42},
      {},
      None,
      "Kommanditbolag",
    ]
    for snapshot in snapshots:
      assert planned_legal_form_of_snapshot(snapshot) is None, snapshot
