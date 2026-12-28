"""The SIE import's pure helpers (ports of src/lib/import/__tests__/chart-plan.test.ts, sie-artifact-scan.test.ts,
sie-file-extensions.test.ts and the isVoucherOnlySIE cases of sie-voucher-only.test.ts). The mojibake literals (CP437 bytes read as Windows-1252) are the
subject under test and must stay byte-exact."""

import json
import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from api.common.structured_errors import get_error_entry
from api.sie import service
from api.sie.account_mapper import get_mapping_stats
from api.sie.artifact_scan import SIE_ARTIFACT_THRESHOLD, SieArtifactScan, format_sie_artifact_warning, scan_sie_for_cp1252_artifacts
from api.sie.chart_plan import plan_chart_changes
from api.sie.file_extensions import (
  SIE_FILE_EXTENSION_PATTERN_SOURCE,
  SIE_FILE_EXTENSIONS,
  SIE_FILE_EXTENSIONS_EN,
  SIE_FILE_EXTENSIONS_SV,
  has_sie_file_extension,
  lacks_file_extension,
)
from api.sie.voucher_only import is_voucher_only_sie
from api.tests.import_export import sie_fakes
from api.tests.import_export.test_sie_parse_route import CLEAN_SIE, MOJIBAKE_SIE

_MESSAGES = Path(__file__).resolve().parents[6] / "apps" / "web" / "src" / "messages"


def _mapping(source: str, target: str, **values: Any) -> dict[str, Any]:
  return {
    "sourceAccount": source,
    "targetAccount": target,
    "sourceName": "",
    "targetName": "",
    "confidence": 1,
    "matchType": "exact",
    "isOverride": False,
    **values,
  }


class TestPlanChartChanges:
  def test_splits_the_targets_into_new_and_existing(self) -> None:
    mappings = [
      _mapping("1930", "1930", sourceName="Företagskonto"),
      _mapping("6110", "6110", targetName="Kontorsmateriel"),
      _mapping("3010", "3010", sourceName="Konsultarvoden"),
    ]
    assert plan_chart_changes(mappings, {"1930"}) == {
      "toCreate": 2,
      "existing": 1,
      "sample": [{"number": "3010", "name": "Konsultarvoden"}, {"number": "6110", "name": "Kontorsmateriel"}],
    }

  def test_names_an_identity_mapped_account_after_the_file(self) -> None:
    plan = plan_chart_changes([_mapping("1930", "1930", sourceName="Företagskonto Swedbank", targetName="Företagskonto/checkkonto")], set())
    assert plan["sample"] == [{"number": "1930", "name": "Företagskonto Swedbank"}]

  def test_names_a_remapped_account_after_its_target(self) -> None:
    plan = plan_chart_changes([_mapping("1910", "1930", sourceName="Kassa", targetName="Företagskonto/checkkonto")], set())
    assert plan["sample"] == [{"number": "1930", "name": "Företagskonto/checkkonto"}]

  def test_counts_two_sources_on_one_target_once(self) -> None:
    plan = plan_chart_changes([_mapping("1910", "1930"), _mapping("1920", "1930")], set())
    assert (plan["toCreate"], plan["existing"]) == (1, 0)

  def test_leaves_an_unmapped_source_out_of_both_counts(self) -> None:
    plan = plan_chart_changes([_mapping("9030", "", sourceName="Obokat resultat"), _mapping("1930", "1930")], {"1930"})
    assert plan == {"toCreate": 0, "existing": 1, "sample": []}

  def test_caps_the_sample_but_not_the_count(self) -> None:
    plan = plan_chart_changes([_mapping(str(4010 + i), str(4010 + i)) for i in range(12)], set())
    assert (plan["toCreate"], len(plan["sample"]), plan["sample"][0]["number"]) == (12, 8, "4010")


def test_mapping_stats_count_by_type_and_average_the_mapped_rows() -> None:
  mappings = [
    _mapping("1930", "1930"),
    _mapping("4056", "4056", matchType="bas_range", confidence=0.8),
    _mapping("9999", "2999", matchType="class", confidence=0.5),
    _mapping("0999", "", matchType="manual", confidence=0),
  ]
  stats = get_mapping_stats(mappings)
  assert stats.pop("averageConfidence") == pytest.approx(2.3 / 3)
  # An unmapped row is not uncertain: it is unmapped.
  assert stats == {"total": 4, "mapped": 3, "unmapped": 1, "exact": 1, "basRange": 1, "name": 0, "class": 1, "manual": 1, "lowConfidence": 1}
  assert get_mapping_stats([])["averageConfidence"] == 0


class TestVoucherOnly:
  HEADER = ("#FLAGGA 0", "#SIETYP 4", "#RAR 0 20260101 20261231")
  VOUCHER = ('#VER "" 1 20260315 "Kortköp"', "{", "#TRANS 6110 {} 250.00", "#TRANS 2890 {} -250.00", "}")

  @pytest.mark.parametrize(
    ("lines", "expected"),
    [
      (VOUCHER, True),
      (("#IB 0 1930 1000.00", "#UB 0 1930 1000.00", "#RES 0 6110 250.00", *VOUCHER), False),
      (("#RES 0 6110 250.00", *VOUCHER), False),
      (("#UB 0 1930 1000.00",), False),
    ],
  )
  def test_is_true_for_verifikat_without_any_balance(self, monkeypatch: pytest.MonkeyPatch, lines: tuple[str, ...], expected: bool) -> None:
    sie_fakes.install(monkeypatch)
    assert is_voucher_only_sie(service.parse_sie_file("\n".join([*self.HEADER, *lines]))) is expected

  def test_object_balances_are_balances(self) -> None:
    balances = {"openingBalances": [], "closingBalances": [], "resultBalances": []}
    assert is_voucher_only_sie({"vouchers": [{}], **balances, "objectClosingBalances": [{}]}) is False


def _voucher(description: str, *lines: str | None) -> dict[str, Any]:
  return {"series": "A", "number": 1, "date": date(2024, 1, 15), "description": description, "lines": [{"account": "1930", "description": d} for d in lines]}


def _scan(names: list[str], *vouchers: dict[str, Any]) -> SieArtifactScan:
  return scan_sie_for_cp1252_artifacts({"accounts": [{"number": "1930", "name": name} for name in names], "vouchers": list(vouchers)})


class TestArtifactScan:
  def test_flags_account_names_and_voucher_texts(self) -> None:
    scan = _scan(["F”retagskonto", "Ink”p tj„nster inom EU"], _voucher("L”neutbetalning"))
    assert (scan.flagged, scan.artifact_count) == (True, 3)
    assert scan.samples == ["F”retagskonto", "Ink”p tj„nster inom EU", "L”neutbetalning"]

  def test_counts_line_descriptions(self) -> None:
    scan = _scan(["Bank"], _voucher("Banktransaktion", "BANKTJŽNSTER", None, "UTLŽGG"))
    assert (scan.flagged, scan.artifact_count, scan.samples) == (True, 2, ["BANKTJŽNSTER", "UTLŽGG"])

  def test_does_not_flag_clean_swedish_or_spaced_typography(self) -> None:
    scan = _scan(["Företagskonto", "Kundfordringar \u2013 delad faktura"], _voucher("Löneutbetalning", "Inköp tjänster inom EU", "Avvaktar underlag …"))
    assert (scan.flagged, scan.artifact_count, scan.samples) == (False, 0, [])

  def test_one_odd_text_is_not_enough(self) -> None:
    scan = _scan(["Företagskonto"], _voucher("Betalning McDonald’s"))
    assert (scan.flagged, scan.artifact_count, SIE_ARTIFACT_THRESHOLD) == (False, 1, 2)

  def test_caps_the_samples_at_three_distinct_texts(self) -> None:
    names = ["Ink”p material", "Ink”p material", "Ink”p tj„nster inom EU", "L”ner tj„nstem„n", "Arbetsgivaravgifter l”n"]
    scan = _scan(names, _voucher("L”neutbetalning"))
    assert (scan.artifact_count, scan.samples) == (6, ["Ink”p material", "Ink”p tj„nster inom EU", "L”ner tj„nstem„n"])

  def test_flags_a_parsed_file(self, monkeypatch: pytest.MonkeyPatch) -> None:
    sie_fakes.install(monkeypatch)
    flagged = scan_sie_for_cp1252_artifacts(service.parse_sie_file(MOJIBAKE_SIE.removeprefix("\ufeff")))
    assert (flagged.flagged, flagged.artifact_count) == (True, 3)
    clean = scan_sie_for_cp1252_artifacts(service.parse_sie_file(CLEAN_SIE.removeprefix("\ufeff")))
    assert (clean.flagged, clean.artifact_count) == (False, 0)

  def test_the_warning_names_the_count_and_the_first_sample(self) -> None:
    message = format_sie_artifact_warning(SieArtifactScan(3, ["Ink”p tj„nster inom EU", "L”neutbetalning"]))
    for part in ("felaktigt teckenkodad", "3 textfält", '"Ink”p tj„nster inom EU"', "blockeras inte"):
      assert part in message
    bare = format_sie_artifact_warning(SieArtifactScan(2, []))
    assert "till exempel" not in bare
    assert "2 textfält" in bare


class TestFileExtensions:
  """One list and every sentence that names it: they were separate literals once and drifted (#2546, `.si`)."""

  @pytest.mark.parametrize("extension", [".se", ".sie", ".si"])
  def test_accepts_every_sie_extension_in_any_case(self, extension: str) -> None:
    assert SIE_FILE_EXTENSIONS == (".se", ".sie", ".si")
    assert has_sie_file_extension(f"bokforing{extension}")
    assert has_sie_file_extension(f"BOKFORING{extension.upper()}")

  @pytest.mark.parametrize("filename", ["bokforing.txt", "bokforing.zip", "bokforing.sie.zip", "bokforing", ".se.pdf"])
  def test_rejects_other_extensions(self, filename: str) -> None:
    assert not has_sie_file_extension(filename)

  def test_the_published_pattern_gives_the_same_verdict(self) -> None:
    assert SIE_FILE_EXTENSION_PATTERN_SOURCE == r"\.(se|sie|si)$"
    names = "bokforing.se|BOKFORING.SI|export.sie|bokforing.txt|bokforing.zip|bokforing.sie.zip|bokforing|.se.pdf|Bokföring 2025|bokforing.sek"
    for name in names.split("|"):
      assert bool(re.search(SIE_FILE_EXTENSION_PATTERN_SOURCE, name, re.IGNORECASE)) == has_sie_file_extension(name), name

  def test_tells_a_file_saved_without_an_extension_from_one_with_another(self) -> None:
    for name in ("bokforing", "Bokföring 2025", "export 2024-12-31", "SIE4 export."):
      assert lacks_file_extension(name), name
    for name in ("bokforing.se", "bokforing.si", "bokforing.txt", "bokforing.zip", "bokforing.pdf"):
      assert not lacks_file_extension(name), name

  def test_every_sentence_names_every_extension(self) -> None:
    entry = get_error_entry("SIE_PARSE_INVALID_TYPE")
    assert entry is not None
    for sentence in (SIE_FILE_EXTENSIONS_SV, SIE_FILE_EXTENSIONS_EN, entry.message_sv, entry.message_en):
      assert [extension for extension in SIE_FILE_EXTENSIONS if extension not in sentence] == []

  @pytest.mark.parametrize("locale", ["sv", "en"])
  def test_the_onboardings_turn_away_reasons_exist(self, locale: str) -> None:
    books = json.loads((_MESSAGES / f"{locale}.json").read_text())["books"]
    assert "{extensions}" in books["sie_wrong_type"]
    assert ".se" in books["sie_no_extension"]
