"""#3312 (port of src/lib/import/__tests__/sie-class9-every-entry.test.ts): a Fortnox year with amounts on class 9 was
refused on every provider retry with SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS, while the same file went through the upload. The
rule that sends class 9 amounts to 2999 ran only in the upload's parse route; the provider fetch built its mappings with
suggest_mappings alone, so a 9xxx target reached the job from a stored mapping, from the company's own chart row or from
the onboarding step's self-map of a blank target. suggest_sie_mappings is the one decision both run.

FY2025 carries the class 9 definitions unused; FY2026 carries hour statistics inside class 9 and one 9999 OBS posting
against the bank."""

from decimal import Decimal
from typing import Any

import pytest
from api.accounts.bas_data import BAS_REFERENCE
from api.common.api_schemas.sie import SIEJobMappingsSchema
from api.common.zod import parse, zod_output
from api.sie.account_mapper import is_system_account, suggest_mappings
from api.sie.import_jobs import SIEJobValidationError
from api.sie.service import merge_parsed_sie_files, parse_sie_file, prepare_sie_vouchers, suggest_sie_mappings, validate_sie_job_input

pytestmark = pytest.mark.needs_stub(
  "api.sie.service: parse_sie_file, merge_parsed_sie_files, suggest_sie_mappings, validate_sie_job_input, prepare_sie_vouchers"
)

CHART = """#KONTO 1930 "Företagskonto"
#KONTO 2099 "Årets resultat"
#KONTO 3001 "Försäljning tjänster"
#KONTO 9000 "Debiterbar tid"
#KONTO 9010 "Motkonto tid"
#KONTO 9999 "OBS-konto\""""

HEADER = """#FLAGGA 0
#PROGRAM "Fortnox" 3.0
#SIETYP 4
#FNAMN "Konsultbolaget AB\""""

FY2025 = f"""{HEADER}
#RAR 0 20250101 20251231
{CHART}
#VER A 1 20250115 "Faktura 1"
{{
#TRANS 1930 {{}} 1000.00
#TRANS 3001 {{}} -1000.00
}}"""

# A1 is hour statistics only, A2 an invoice that also carries its hours, A3 an unidentified payment on the OBS-konto.
FY2026 = f"""{HEADER}
#RAR 0 20260101 20261231
#RAR -1 20250101 20251231
{CHART}
#IB 0 1930 1000.00
#IB 0 2099 -1000.00
#VER A 1 20260110 "Tidrapport vecka 2"
{{
#TRANS 9000 {{}} 4000.00
#TRANS 9010 {{}} -4000.00
}}
#VER A 2 20260131 "Faktura 2"
{{
#TRANS 1930 {{}} 2500.00
#TRANS 3001 {{}} -2500.00
#TRANS 9000 {{}} 1200.00
#TRANS 9010 {{}} -1200.00
}}
#VER A 3 20260215 "Okänd inbetalning"
{{
#TRANS 1930 {{}} 500.00
#TRANS 9999 {{}} -500.00
}}
#RES 0 3001 -2500.00
#RES 0 9000 5200.00
#RES 0 9010 -5200.00"""

OPTIONS = {"filename": "fy2026.se", "createFiscalPeriod": True, "importOpeningBalances": True, "importTransactions": True}
CLASS_9 = ("9000", "9010", "9999")

type Rows = list[dict[str, Any]]

STORED_SELF_MAPS: Rows = [{"source_account": n, "source_name": "", "target_account": n, "confidence": 1, "match_type": "exact"} for n in CLASS_9]
CHART_WITH_CLASS_9: Rows = [
  {"account_number": "9000", "account_name": "Debiterbar tid"},
  {"account_number": "9010", "account_name": "Motkonto tid"},
  {"account_number": "9999", "account_name": "OBS-konto"},
]
BAS: Rows = [dict(account) for account in BAS_REFERENCE]

STATES = pytest.mark.parametrize(
  ("chart", "stored"),
  [([], STORED_SELF_MAPS), (CHART_WITH_CLASS_9, None), ([], None)],
  ids=["a stored 9xxx mapping", "9xxx rows in the company chart", "neither"],
)


def _targets(chart: Rows) -> Rows:
  own = {account["account_number"] for account in chart}
  return [*chart, *(account for account in BAS if account["account_number"] not in own)]


def _provider(chart: Rows, stored: Rows | None) -> Rows:
  merged = merge_parsed_sie_files([parse_sie_file(FY2025), parse_sie_file(FY2026)])
  accounts = [account for account in merged["accounts"] if not is_system_account(account["number"])]
  return suggest_sie_mappings(merged, _targets(chart), stored, accounts)["mappings"]


def _upload(stored: Rows | None) -> Rows:
  return suggest_sie_mappings(parse_sie_file(FY2026), BAS, stored)["mappings"]


def _target(mappings: Rows, source: str) -> str:
  return next(m["targetAccount"] for m in mappings if m["sourceAccount"] == source)


def _validate(mappings: Any) -> None:
  validate_sie_job_input(FY2026, parse_sie_file(FY2026), zod_output(parse(SIEJobMappingsSchema, mappings)), OPTIONS)


def _prepare(mappings: Rows) -> list[tuple[str, list[tuple[str, Decimal, Decimal]]]]:
  account_map = {m["sourceAccount"]: m["targetAccount"] for m in mappings}
  account_ids = {number: f"acc-{number}" for number in account_map.values()}
  prepared = prepare_sie_vouchers(parse_sie_file(FY2026), account_map, "A", "import-1", start_ordinal=0, has_current_year_ib=True, account_ids=account_ids)
  assert prepared["skippedDetails"] == []
  return [
    (entry["sourceId"], [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in entry["lines"]])
    for entry in prepared["preparedEntries"]
  ]


class TestClass9OnEveryEntry:
  def test_suggest_mappings_alone_hands_the_job_a_9xxx_target(self) -> None:
    merged = merge_parsed_sie_files([parse_sie_file(FY2025), parse_sie_file(FY2026)])
    before: list[Any] = suggest_mappings(merged["accounts"], _targets([]), STORED_SELF_MAPS)
    assert _target(before, "9999") == "9999"
    with pytest.raises(SIEJobValidationError) as refused:
      _validate(before)
    assert refused.value.code == "SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS"

  @STATES
  def test_the_provider_fetch_sends_class_9_amounts_to_2999(self, chart: Rows, stored: Rows | None) -> None:
    mappings = _provider(chart, stored)
    by_source = {m["sourceAccount"]: (m["targetAccount"], m["matchType"]) for m in mappings}
    assert [by_source[number] for number in CLASS_9] == [("2999", "class")] * 3
    _validate(mappings)

  @STATES
  def test_both_paths_prepare_the_same_balanced_verifikat(self, chart: Rows, stored: Rows | None) -> None:
    entries = _prepare(_provider(chart, stored))
    assert entries == _prepare(_upload(stored))
    assert [source_id for source_id, _ in entries] == ["A1", "A2", "A3"]
    for _, lines in entries:
      assert sum(debit for _, debit, _ in lines) == sum(credit for _, _, credit in lines) > 0
      assert all("1" <= account[0] <= "8" and len(account) == 4 for account, _, _ in lines)
    assert entries[2][1] == [("1930", 500, 0), ("2999", 0, 500)]

  def test_keeps_an_unused_class_9_definition_under_its_own_number(self) -> None:
    """#2605."""
    mappings = suggest_sie_mappings(merge_parsed_sie_files([parse_sie_file(FY2025)]), _targets([]), STORED_SELF_MAPS)["mappings"]
    assert [_target(mappings, number) for number in CLASS_9] == list(CLASS_9)
