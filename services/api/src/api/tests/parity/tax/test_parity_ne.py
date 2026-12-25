"""The NE-bilaga and its SRU files against Accounted, recorded by docs/port/tools/parity/record_tax_ne.py
(parity:tax_ne_oracle.ts).

- ne_tables: the BAS account and balance ranges, the labels and the SRU field codes.
- ne_declaration: the whole declaration (rutor, balansräkning, sida 2, breakdowns, warnings, refusals) and both SRU files byte
  for byte (their time stamps aside) over 600 planted years, with the tax adjustments Accounted detected in them.
- ne_sru_encoding: the ISO 8859-1 bytes.
"""

import re
from datetime import UTC, datetime
from typing import Any

import pytest
from api.companies.org_number import StoredIdentity
from api.reports import service as reports
from api.tax.ne_bilaga import engine, sru_generator, types
from api.tax.sru.encoding import encode_iso_8859_1


def test_the_tables(parity_fixture: Any) -> None:
  [case] = parity_fixture("tax/ne_tables.expected.json.gz").cases
  assert {
    "ranges": [list(r) for r in engine.NE_ACCOUNT_RANGES],
    "balance_ranges": [list(r) for r in engine.NE_BALANCE_RANGES],
    "assets": list(types.NE_ASSET_RUTOR),
    "liabilities": list(types.NE_LIABILITY_RUTOR),
    "balans_labels": types.NE_BALANS_LABELS,
    "sida2_labels": types.NE_SIDA2_LABELS,
    "balans_codes": sru_generator.NE_BALANS_FIELD_CODES,
    "codes": sru_generator.NE_SRU_FIELD_CODES,
    "sida2_codes": [sru_generator.R12_FIELD_CODE, sru_generator.R13_FIELD_CODE, sru_generator.R14_FIELD_CODE],
  } == case.result


def _stamped(text: str) -> str:
  return re.sub(r"^(#SKAPAD|#IDENTITET [0-9]{12}) [0-9]{8} [0-9]{6}\r$", r"\1 X\r", text, flags=re.MULTILINE)


@pytest.mark.asyncio
async def test_the_declaration_and_its_sru_files(parity_fixture: Any, monkeypatch: pytest.MonkeyPatch) -> None:
  case: dict[str, Any] = {}

  class Repository:
    def __init__(self, _session: Any, _company_id: Any) -> None: ...

    async def fiscal_period(self, _period_id: str) -> dict[str, Any]:
      return case["period"]

    async def company_settings(self) -> dict[str, Any]:
      return case["settings"]

  async def identity(_session: Any, _company_id: Any, settings: dict[str, Any]) -> StoredIdentity:
    return StoredIdentity(org_number=settings["org_number"], entity_type=settings["entity_type"])

  async def trial_balance(_session: Any, _company_id: Any, _period_id: str, *, closing_entry: str) -> dict[str, Any]:
    assert closing_entry == "exclude-final"
    return {"rows": case["rows"]}

  async def adjustments(*_: Any) -> dict[str, Any]:
    return case["adjustments"]

  monkeypatch.setattr(engine, "DeclarationRepository", Repository)
  monkeypatch.setattr(engine, "company_identity_from", identity)
  monkeypatch.setattr(reports, "generate_trial_balance", trial_balance)
  monkeypatch.setattr(reports, "load_booked_tax_adjustments", adjustments)

  cases = parity_fixture("tax/ne_declaration.expected.json.gz").cases
  assert len(cases) == 600
  session: Any = None
  refused = 0
  for index, recorded in enumerate(cases):
    theirs = recorded.result
    case.clear()
    case.update({**recorded.args[0], "adjustments": theirs["adjustments"]})
    ours = await engine.generate_ne_declaration(session, "company", "now")
    assert ours == theirs["declaration"], index
    refused += bool(ours["sruBlockers"])
    submission = sru_generator.generate_ne_sru_submission({**ours, "sruBlockers": []}, now=datetime(2026, 1, 5, 10, tzinfo=UTC))
    assert _stamped(submission["infoSru"]) == theirs["info"].replace("#PROGRAM accounted ", "#PROGRAM fortknox "), index
    assert _stamped(submission["blanketterSru"]) == theirs["blanketter"], index
    assert sru_generator.get_zip_filename(ours) == theirs["zip"], index
  assert 100 < refused < 500


def test_the_encoding(parity_fixture: Any) -> None:
  for case in parity_fixture("tax/ne_sru_encoding.expected.json.gz").cases:
    assert list(encode_iso_8859_1(case.args[0])) == case.result
