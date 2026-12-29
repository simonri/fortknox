"""Where an SIE file's accounts are booked (port of src/lib/import/__tests__/sie-preview-mappings.test.ts)."""

from datetime import UTC, datetime
from typing import Any

import pytest
from api.accounts.bas_data import BAS_REFERENCE
from api.common.api_schemas.sie import SIEJobMappingsSchema
from api.common.zod import parse, zod_output
from api.sie.account_mapper import get_mapping_stats, suggest_mappings, validate_mappings
from api.sie.account_sync import build_sie_account_rows
from api.sie.import_jobs import SIEJobValidationError
from api.sie.parser import parse_sie_file
from api.sie.preview_mappings import prepare_sie_preview_mappings, remapped_sie_accounts, remapped_sie_accounts_text, suggest_sie_mappings
from api.sie.service import validate_sie_job_input
from api.sie.used_accounts import only_used_sie_mappings, sie_used_accounts

type Rows = list[dict[str, Any]]

LEDGER = """#SIETYP 4
#RAR 0 20260101 20261231
#KONTO 1930 "Bank"
#KONTO 3001 "Sales"
#VER A 1 20260201 "Sale"
{
#TRANS 1930 {} 100
#TRANS 3001 {} -100
}"""
OPTIONS = {"filename": "test.se", "createFiscalPeriod": True, "importTransactions": True, "importOpeningBalances": True}
BAS: Rows = [dict(account) for account in BAS_REFERENCE]


def _preview(source: str, stored: Rows | None = None) -> dict[str, Any]:
  return suggest_sie_mappings(parse_sie_file(source), BAS, stored)


def _numbers(accounts: Rows) -> list[str]:
  return [account["number"] for account in accounts]


def _sources(mappings: Rows) -> list[str]:
  return [mapping["sourceAccount"] for mapping in mappings]


def _of(result: dict[str, Any], source: str) -> dict[str, Any]:
  return next(mapping for mapping in result["mappings"] if mapping["sourceAccount"] == source)


def _sent(mappings: Rows) -> Rows:
  """The mappings as the job's schema passes them."""
  return zod_output(parse(SIEJobMappingsSchema, mappings))


def _validate(source: str, mappings: Rows) -> None:
  validate_sie_job_input(source, parse_sie_file(source), _sent(mappings), OPTIONS)


def _created(mappings: Rows) -> list[str]:
  return [row["account_number"] for row in build_sie_account_rows("company", "user", mappings)]


class TestAccountBoundaries:
  def test_keeps_unused_odd_numbers_in_the_source_without_a_made_up_target(self) -> None:
    source = '#KONTO 999 "Unused"\n#KONTO 193000 "Unused subaccount"\n' + LEDGER
    result = _preview(source)
    assert _numbers(result["archivedOnlyAccounts"]) == ["999", "193000"]
    assert _sources(result["mappings"]) == ["1930", "3001"]
    _validate(source, result["mappings"])
    assert _created(_sent(result["mappings"])) == ["1930", "3001"]

  def test_counts_the_2999_suggestion_as_uncertain(self) -> None:
    """#2539: every step counts the uncertain ones the same way."""
    mappings = _preview(LEDGER.replace("1930", "9999"))["mappings"]
    assert get_mapping_stats(mappings)["lowConfidence"] == 1
    assert validate_mappings(mappings)["lowConfidenceAccounts"] == ["9999"]

  def test_sends_a_used_class_9_account_to_2999_and_keeps_an_unused_one(self) -> None:
    source = LEDGER.replace("1930", "9999")
    result = _preview(source)
    assert _of(result, "9999") == {
      "sourceAccount": "9999",
      "sourceName": "Bank",
      "targetAccount": "2999",
      "targetName": "OBS-konto",
      "confidence": 0.5,
      "matchType": "class",
      "isOverride": False,
    }
    _validate(source, result["mappings"])
    assert _of(_preview('#KONTO 9999 "OBS"\n' + LEDGER), "9999")["targetAccount"] == "9999"

  def test_the_job_names_the_accounts_of_an_unsupported_class(self) -> None:
    source = LEDGER.replace("1930", "9999")
    chosen = [{**m, "targetAccount": "9998", "targetName": "Internt"} if m["sourceAccount"] == "9999" else m for m in _preview(source)["mappings"]]
    with pytest.raises(SIEJobValidationError) as refused:
      _validate(source, chosen)
    assert (refused.value.code, refused.value.details) == ("SIE_IMPORT_UNSUPPORTED_ACCOUNT_CLASS", {"account_numbers": ["9998"]})

  @pytest.mark.parametrize("number", ["999", "19300", "193000", "0099"])
  def test_a_used_odd_number_needs_a_target_chosen_by_hand(self, number: str) -> None:
    source = LEDGER.replace("1930", number)
    result = _preview(source)
    assert (result["archivedOnlyAccounts"], result["excludedSystemAccounts"]) == ([], [])
    assert _of(result, number)["targetAccount"] == ""
    _validate(source, [{**m, "targetAccount": "1930"} if m["sourceAccount"] == number else m for m in result["mappings"]])

  @pytest.mark.parametrize("tag", ["#IB 0", "#UB -1", "#UB 0", "#RES 0"])
  def test_an_account_with_a_balance_is_not_unused(self, tag: str) -> None:
    result = _preview(f'#KONTO 193000 "Balance"\n{LEDGER}\n{tag} 193000 100')
    assert result["archivedOnlyAccounts"] == []
    assert _of(result, "193000")["targetAccount"] == ""

  @pytest.mark.parametrize(
    "records",
    [
      '#VER A 2 20260202 "Offset"\n{\n#TRANS 999 {} 100\n#TRANS 999 {} -100\n}',
      "#IB 0 999 invalid",
      '#VER A 2 20260202 "Corrected"\n{\n#BTRANS 999 {} 100\n#TRANS 1930 {} 100\n#TRANS 3001 {} -100\n}',
    ],
    ids=["amounts that net to zero", "an unreadable amount", "a struck line"],
  )
  def test_every_trace_of_an_account_counts(self, records: str) -> None:
    assert _preview(f'#KONTO 999 "Source"\n{LEDGER}\n{records}')["archivedOnlyAccounts"] == []

  def test_leaves_out_only_the_unused_system_accounts(self) -> None:
    result = _preview('#KONTO 9999 "Unused custom"\n#KONTO 0099 "Unused internal"\n' + LEDGER)
    assert _of(result, "9999")["targetAccount"] == "9999"
    assert (_numbers(result["excludedSystemAccounts"]), result["archivedOnlyAccounts"]) == (["0099"], [])

  def test_a_custom_account_with_only_zero_balances_needs_no_target(self) -> None:
    result = _preview(f'#KONTO 9999 "Zero balance"\n{LEDGER}\n#IB 0 9999 0\n#UB 0 9999 0')
    assert _of(result, "9999")["targetAccount"] == "9999"

  def test_records_the_reverse_charge_basis_pair_beside_a_cost_account(self) -> None:
    """crm#1096. Evidence for the VAT prefill, which the job's mappings do not carry."""
    source = """#SIETYP 4
#RAR 0 20260101 20261231
#KONTO 1930 "Bank"
#KONTO 5420 "Programvaror"
#KONTO 4535 "Inköp tjänster EU"
#KONTO 4599 "Justering omvänd moms"
#VER A 1 20260129 "Inköp"
{
#TRANS 1930 {} -100
#TRANS 5420 {} 100
#TRANS 4535 {} 100
#TRANS 4599 {} -100
}"""
    mappings = _preview(source)["mappings"]
    at = int(datetime(2026, 1, 29, tzinfo=UTC).timestamp() * 1000)
    pair = {"pairs": [{"legs": ["4535"], "offsets": ["4599"], "vouchers": 1, "lastAt": at}]}
    assert {m["sourceAccount"]: m["rcBasisPair"] for m in mappings if "rcBasisPair" in m} == {"5420": pair}
    assert not any("rcBasisPair" in mapping for mapping in _sent(mappings))

  @pytest.mark.parametrize(("stored", "kept"), [("193000", ""), ("9999", ""), ("1940", "1940")])
  def test_clears_a_stored_target_that_cannot_hold_the_amounts(self, stored: str, kept: str) -> None:
    parsed = parse_sie_file(LEDGER)
    suggested: Rows = suggest_mappings(parsed["accounts"], BAS)
    assert prepare_sie_preview_mappings(parsed, [{**suggested[0], "targetAccount": stored}])["mappings"][0]["targetAccount"] == kept


class TestOnlyTheAccountsTheFileUses:
  """#63. 2440 and 6110 are defined, as in a provider's whole chart, but nothing in the file touches them."""

  CHART = '#KONTO 2440 "Leverantörsskulder"\n#KONTO 6110 "Kontorsmateriel"\n'

  def unused(self, records: str = "", chart: str = "") -> list[str]:
    return _numbers(_preview(f"{self.CHART}{chart}{LEDGER}\n{records}")["unusedAccounts"])

  def test_names_the_unused_bas_accounts_and_keeps_every_used_one(self) -> None:
    source = self.CHART + LEDGER
    result = _preview(source)
    assert result["unusedAccounts"] == [{"number": "2440", "name": "Leverantörsskulder"}, {"number": "6110", "name": "Kontorsmateriel"}]
    assert result["unusedOwnAccounts"] == []
    # By default the file's chart is kept (#2605).
    assert _sources(result["mappings"]) == ["2440", "6110", "1930", "3001"]
    assert _sources(only_used_sie_mappings(parse_sie_file(source), result["mappings"])) == ["1930", "3001"]

  def test_a_voucher_line_counts_whatever_its_amount(self) -> None:
    assert self.unused('#VER A 2 20260202 "Noll"\n{\n#TRANS 6110 {} 0\n#TRANS 1930 {} 0\n}') == ["2440"]
    corrected = '#VER A 2 20260202 "Rättad"\n{\n#BTRANS 6110 {} 100\n#RTRANS 2440 {} 100\n#TRANS 2440 {} 100\n#TRANS 3001 {} -100\n}'
    assert self.unused(corrected) == []

  @pytest.mark.parametrize("tag", ["#IB 0", "#IB -1", "#UB 0", "#UB -1", "#RES 0", "#RES -1"])
  def test_a_balance_with_an_amount_counts(self, tag: str) -> None:
    assert self.unused(f"{tag} 2440 -100") == ["6110"]

  def test_an_object_balance_with_an_amount_counts(self) -> None:
    assert self.unused('#OIB 0 2440 {6 "P1"} -100', '#DIM 6 "Projekt"\n#OBJEKT 6 "P1" "Projekt 1"\n') == ["6110"]

  def test_zero_balances_do_not_count(self) -> None:
    assert self.unused("#IB 0 2440 0\n#UB 0 2440 0.00\n#RES 0 6110 0") == ["2440", "6110"]
    zero_only = _preview(f'#KONTO 193000 "Underkonto"\n{LEDGER}\n#IB 0 193000 0')
    assert _of(zero_only, "193000")["targetAccount"] == ""
    assert (zero_only["unusedAccounts"], _numbers(zero_only["unusedOwnAccounts"])) == ([], ["193000"])

  def test_keeps_the_companys_own_unused_accounts(self) -> None:
    source = f'{self.CHART}#KONTO 1932 "Sparkonto"\n#KONTO 6111 "Egen kostnad"\n{LEDGER}'
    result = _preview(source)
    assert _numbers(result["unusedAccounts"]) == ["2440", "6110"]
    assert result["unusedOwnAccounts"] == [{"number": "1932", "name": "Sparkonto"}, {"number": "6111", "name": "Egen kostnad"}]
    assert _sources(only_used_sie_mappings(parse_sie_file(source), result["mappings"])) == ["1932", "6111", "1930", "3001"]

  def test_an_account_whose_amount_could_not_be_read_counts(self) -> None:
    assert self.unused("#IB 0 2440 invalid") == ["6110"]
    assert "2440" in sie_used_accounts(parse_sie_file(f"{self.CHART}{LEDGER}\n#IB 0 2440 invalid"))

  def test_never_lists_what_is_not_created_either_way(self) -> None:
    result = _preview(f'#KONTO 0099 "Internt"\n#KONTO 999 "Kort"\n{self.CHART}{LEDGER}')
    listed = [_numbers(result[key]) for key in ("excludedSystemAccounts", "archivedOnlyAccounts", "unusedAccounts")]
    assert listed == [["0099"], ["999"], ["2440", "6110"]]

  def test_creates_the_used_and_the_own_accounts_and_passes_the_jobs_check(self) -> None:
    source = f'{self.CHART}#KONTO 9999 "Oanvänt OBS"\n{LEDGER}\n#IB 0 1930 500\n#IB 0 2440 -500'
    kept = _sent(only_used_sie_mappings(parse_sie_file(source), _preview(source)["mappings"]))
    assert sorted(_sources(kept)) == ["1930", "2440", "3001", "9999"]
    _validate(source, kept)
    assert sorted(_created(kept)) == ["1930", "2440", "3001", "9999"]


class TestAccountsBookedOnAnotherNumber:
  """crm#1684: the ways in without a mapping page name the accounts a remembered or chosen mapping moves."""

  FILE = """#SIETYP 4
#RAR 0 20260101 20261231
#KONTO 1930 "Bank"
#KONTO 2640 "Ingående moms"
#KONTO 3041 "Sales 25"
#KONTO 3047 "Sales other"
#KONTO 3049 "Unused"
#VER B 1 20260216 "Invoice"
{
#TRANS 1930 {} 125
#TRANS 2640 {} 0
#TRANS 3047 {} -125
}"""

  def remapped(self, *mappings: tuple[str, str]) -> list[dict[str, str]]:
    return remapped_sie_accounts(parse_sie_file(self.FILE), [{"sourceAccount": source, "targetAccount": target} for source, target in mappings])

  def test_lists_a_used_account_booked_on_another_number(self) -> None:
    assert self.remapped(("1930", "1930"), ("3047", "3041")) == [{"source": "3047", "target": "3041"}]

  def test_the_mapper_itself_moves_none(self) -> None:
    result = _preview(self.FILE)
    assert _of(result, "3047")["targetAccount"] == "3047"
    assert remapped_sie_accounts(parse_sie_file(self.FILE), result["mappings"]) == []

  def test_applies_a_remembered_mapping_and_names_it(self) -> None:
    stored = {"source_account": "3047", "source_name": "Sales other", "target_account": "3041", "confidence": 1, "match_type": "manual"}
    result = _preview(self.FILE, [stored])
    assert (_of(result, "3047")["targetAccount"], _of(result, "3047")["isOverride"]) == ("3041", True)
    assert remapped_sie_accounts(parse_sie_file(self.FILE), result["mappings"]) == [{"source": "3047", "target": "3041"}]

  def test_skips_unused_unmapped_and_group_header_accounts(self) -> None:
    assert self.remapped(("3049", "3041"), ("1930", ""), ("2640", "2641")) == []

  def test_names_every_pair_in_swedish_and_folds_a_long_list(self) -> None:
    remapped = [{"source": f"304{number}", "target": "3041"} for number in range(3)]
    assert remapped_sie_accounts_text(remapped) == (
      "3 av filens konton bokförs på ett annat kontonummer än i filen (3040 → 3041, 3041 → 3041, 3042 → 3041). "
      + "Kontrollera att det är avsiktligt; annars ska kontot behålla sitt eget nummer."
    )
    assert "(3040 → 3041, 3041 → 3041 samt ytterligare 1)" in remapped_sie_accounts_text(remapped, 2)
