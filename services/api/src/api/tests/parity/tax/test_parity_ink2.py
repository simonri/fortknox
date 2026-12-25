"""The INK2 declaration and its SRU files against Accounted, recorded by docs/port/tools/parity/record_tax_ink2.py
(parity:tax_ink2_oracle.ts).

- ink2_tables: the BAS-to-INK2R mappings, field orders, sign twins and labels, the sign reclassification rules and the
  schablonintäkt rates.
- ink2_declaration: the whole declaration (fields, breakdown, totals, warnings, refusals) and both SRU files byte for byte
  (their time stamps aside) over 600 planted years: open and closed, whole and partial result transfers, brutet and long
  years, fonder reversed and held, deficits, the underskottsregister, saved SRU codes, a previous year with an underskott.
- ink2_display_rows and ink2_sru_stamps: the extra rows as the form names them, and the SRU date, time, amount and blankett
  type over the year with both clock changes.
"""

import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import pytest
from api.closing import asset_building_tax
from api.closing import service as closing
from api.companies.org_number import StoredIdentity
from api.reports import service as reports
from api.reports.sign_reclassification import SIGN_RECLASSIFICATION_RULES
from api.tax.ink2 import engine, prior_year_deficit, sru_generator, types
from api.tax.ink2.account_mappings import INK2R_ACCOUNT_MAPPINGS
from api.tax.sru.envelope import sru_blankett_type
from api.tax.sru.format import sru_amount, sru_date, sru_time

NOW = datetime.fromisoformat("2026-01-05T10:00:00+00:00")


def test_the_tables(parity_fixture: Any) -> None:
  [case] = parity_fixture("tax/ink2_tables.expected.json.gz").cases
  theirs = case.result
  assert [
    [m.sru_code, m.description, m.section, m.normal_balance, [[r.start, r.end, list(r.exclude)] for r in m.account_ranges]] for m in INK2R_ACCOUNT_MAPPINGS
  ] == theirs["mappings"]
  assert list(types.INK2R_ASSET_CODES) == theirs["assets"]
  assert list(types.INK2R_EQUITY_LIABILITY_CODES) == theirs["equity_liabilities"]
  assert list(types.INK2R_INCOME_CODES) == theirs["income"]
  assert [list(twin) for twin in types.INK2R_SIGN_TWINS] == theirs["twins"]
  assert theirs["labels"] == types.INK2R_RUTA_LABELS
  assert [[r.id, r.balance, [list(span) for span in r.ranges], r.mode, r.warning] for r in SIGN_RECLASSIFICATION_RULES] == theirs["rules"]
  for year, rate in theirs["rates"].items():
    if rate is None:
      with pytest.raises(closing.SchablonintaktRateNotConfiguredError):
        closing.get_schablonintakt_rate(int(year))
    else:
      assert closing.get_schablonintakt_rate(int(year)) == rate


class _Session:
  """The savepoint the previous year is read in."""

  def begin_nested(self) -> Any:
    return self

  async def __aenter__(self) -> None:
    return None

  async def __aexit__(self, *_: object) -> None:
    return None


def _planted(monkeypatch: pytest.MonkeyPatch) -> Callable[[dict[str, Any]], Awaitable[types.INK2Declaration]]:
  """The engine over a case's books, where the oracle's stand-ins gave them to Accounted's."""
  case: dict[str, Any] = {}

  def book(period_id: Any) -> dict[str, Any]:
    return case["books"][period_id]

  class Repository:
    def __init__(self, _session: Any, _company_id: Any) -> None: ...

    async def fiscal_period(self, period_id: str) -> dict[str, Any]:
      return book(period_id)["period"]

    async def company_settings(self) -> dict[str, Any]:
      return case["settings"]

    async def saved_sru_codes(self) -> dict[str, str | None]:
      return case["sru_codes"]

    async def tax_year_spans(self) -> list[tuple[str, str]]:
      periods = [*(b["period"] for b in case["books"].values()), *case["other_years"]]
      return [(p["period_start"], p["period_end"]) for p in periods]

  async def identity(_session: Any, _company_id: Any, settings: dict[str, Any]) -> StoredIdentity:
    return StoredIdentity(org_number=settings["org_number"], entity_type=settings["entity_type"])

  async def snapshot(_session: Any, _company_id: Any, period_id: str, _entity_type: Any) -> dict[str, Any]:
    return book(period_id)["adjustments"]

  async def trial_balance(_session: Any, _company_id: Any, period_id: str, *, closing_entry: str) -> dict[str, Any]:
    return {"rows": book(period_id)["pre_closing" if closing_entry == "exclude-final" else "closed"]}

  async def building(_session: Any, _company_id: Any, period: dict[str, Any]) -> dict[str, Any]:
    return book(period["id"])["building"]

  async def previous(_session: Any, _company_id: Any, current: dict[str, Any]) -> dict[str, Any] | None:
    return book(current["previous_period_id"])["period"] if current["previous_period_id"] else None

  monkeypatch.setattr(engine, "Ink2Repository", Repository)
  monkeypatch.setattr(engine, "company_identity_from", identity)
  monkeypatch.setattr(closing, "load_tax_adjustment_snapshot", snapshot)
  monkeypatch.setattr(reports, "generate_trial_balance", trial_balance)
  monkeypatch.setattr(asset_building_tax, "load_building_tax_adjustment", building)
  monkeypatch.setattr(prior_year_deficit, "resolve_previous_fiscal_period", previous)

  async def run(input_: dict[str, Any]) -> types.INK2Declaration:
    case.clear()
    case.update(input_)
    session: Any = _Session()
    return await engine.generate_ink2_declaration(session, "company", input_["period_id"])

  return run


def _stamped(text: str) -> str:
  return re.sub(r"^(#SKAPAD|#IDENTITET [0-9]{12}) [0-9]{8} [0-9]{6}\r$", r"\1 X\r", text, flags=re.MULTILINE)


@pytest.mark.asyncio
async def test_the_declaration_and_its_sru_files(parity_fixture: Any, monkeypatch: pytest.MonkeyPatch) -> None:
  declare = _planted(monkeypatch)
  cases = parity_fixture("tax/ink2_declaration.expected.json.gz").cases
  assert len(cases) == 600
  for index, case in enumerate(cases):
    [input_] = case.args
    ours = await declare(input_)
    theirs = case.result
    expected = {**theirs["declaration"], "warnings": [w.replace("i Accounted, men", "i Fortknox, men") for w in theirs["declaration"]["warnings"]]}
    assert ours == expected, index
    submission = sru_generator.generate_sru_submission({**ours, "sruBlockers": []}, now=NOW)
    assert _stamped(submission["infoSru"]) == theirs["info"].replace("#PROGRAM accounted ", "#PROGRAM fortknox "), index
    assert _stamped(submission["blanketterSru"]) == theirs["blanketter"], index
    assert sru_generator.get_zip_filename(ours) == theirs["zip"], index


def test_the_display_rows(parity_fixture: Any) -> None:
  for case in parity_fixture("tax/ink2_display_rows.expected.json.gz").cases:
    ink2, ink2s = case.args
    assert [
      types.ink2s_building_rows(ink2s),
      types.ink2s_schablonintakt_rows(ink2s),
      types.ink2s_split_adjustment_rows(ink2s),
      types.ink2_pension_tax_rows(ink2),
    ] == case.result


def test_the_sru_stamps(parity_fixture: Any) -> None:
  for case in parity_fixture("tax/ink2_sru_stamps.expected.json.gz").cases:
    instant, amount = case.args
    at = datetime.fromisoformat(instant.replace("Z", "+00:00"))
    assert [sru_date(at), sru_time(at), sru_amount(amount), sru_blankett_type("INK2R", instant[:10])] == case.result, instant
