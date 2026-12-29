"""Ports of src/extensions/general/arcim-migration/__tests__/mapping-targets.test.ts (what the wizard's account dropdown
offers) and mapping-resolution.test.ts (#2212: what a source account the chart lacks resolves to), against a real chart."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.accounts.account_classifier import classify_account
from api.accounts.bas_reference import get_bas_reference
from api.accounts.ops import DbResult
from api.migration_providers import mapping_targets
from api.migration_providers.mapping_targets import MappingTarget, build_mapping_targets
from api.models.user import User
from api.sie.account_mapper import is_group_header_redirect, is_system_account, is_valid_bas_range, mappings_to_map, suggest_mappings, validate_mappings
from api.tests.import_export.arcim import LogSpy, insert_row
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


async def add_account(session: AsyncSession, company: UUID, user: User, number: str, name: str, account_class: int = 3) -> None:
  await insert_row(
    session,
    "chart_of_accounts",
    company_id=company,
    user_id=user.id,
    account_number=number,
    account_name=name,
    account_class=account_class,
    account_group=number[:2],
    account_type="revenue" if account_class == 3 else "expense",
    normal_balance="credit" if account_class == 3 else "debit",
  )


def named(targets: list[MappingTarget], number: str) -> list[str]:
  return [target["account_name"] for target in targets if target["account_number"] == number]


@pytest.mark.asyncio
class TestBuildMappingTargets:
  async def test_offers_a_company_account_bas_does_not_define(self, session: AsyncSession, user: User, company: UUID) -> None:
    await add_account(session, company, user, "3005", "Provisioner inom Sverige")
    assert named(await build_mapping_targets(session, str(company)), "3005") == ["Provisioner inom Sverige"]

  async def test_still_offers_standard_accounts_the_company_has_not_created_and_does_not_warn(self, session: AsyncSession) -> None:
    log = LogSpy()
    targets = await build_mapping_targets(session, str(uuid4()), log)
    assert named(targets, "1930")
    assert len(targets) > 1000
    assert log.lines == []

  async def test_prefers_the_company_name_on_a_collision(self, session: AsyncSession, user: User, company: UUID) -> None:
    await add_account(session, company, user, "3001", "Försäljning konsulttjänster")
    assert named(await build_mapping_targets(session, str(company)), "3001") == ["Försäljning konsulttjänster"]

  async def test_derives_the_class_from_the_number_when_the_row_has_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def read(*_args: Any) -> DbResult:
      return DbResult([{"account_number": "3005", "account_name": "X", "account_class": None}], None)

    monkeypatch.setattr(mapping_targets, "attempt", read)
    [target] = [t for t in await build_mapping_targets(None, "company-1") if t["account_number"] == "3005"]  # type: ignore[arg-type]
    assert target.get("account_class") == 3

  async def test_sorts_by_account_number(self, session: AsyncSession, user: User, company: UUID) -> None:
    await add_account(session, company, user, "3005", "X")
    numbers = [target["account_number"] for target in await build_mapping_targets(session, str(company))]
    assert numbers == sorted(numbers)

  async def test_falls_back_to_bas_with_a_trace_when_the_chart_cannot_be_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(*_args: Any) -> DbResult:
      return DbResult([], DBAPIError("SELECT", {}, Exception("boom")))

    monkeypatch.setattr(mapping_targets, "attempt", fails)
    log = LogSpy()
    targets = await build_mapping_targets(None, "company-1", log)  # type: ignore[arg-type]
    assert len(targets) > 1000
    assert named(targets, "3005") == []
    [(_message, facts)] = log.of("warn")
    assert facts["companyId"] == "company-1"
    assert "boom" in facts["reason"]


@pytest.mark.asyncio
class TestResolvingASourceAccountTheChartLacks:
  async def test_4599_is_in_neither_bas_nor_an_empty_chart(self, session: AsyncSession) -> None:
    assert get_bas_reference("4599") is None
    assert named(await build_mapping_targets(session, str(uuid4())), "4599") == []

  @pytest.mark.parametrize("name", ["Justering inköp", ""])
  async def test_maps_it_onto_its_own_number_with_or_without_a_name(self, session: AsyncSession, name: str) -> None:
    [mapping] = suggest_mappings([{"number": "4599", "name": name}], await build_mapping_targets(session, str(uuid4())))
    assert (mapping["targetAccount"], mapping["targetName"], mapping["matchType"], mapping["confidence"]) == ("4599", name, "bas_range", 0.7)
    assert validate_mappings([mapping]) == {"valid": True, "unmappedAccounts": [], "lowConfidenceAccounts": []}

  @pytest.mark.parametrize(
    ("number", "account_type", "normal_balance"), [("4599", "expense", "debit"), ("1932", "asset", "debit"), ("2093", "equity", "credit")]
  )
  def test_derives_the_created_accounts_type_from_the_number_range(self, number: str, account_type: str, normal_balance: str) -> None:
    assert classify_account(number) == {"account_type": account_type, "normal_balance": normal_balance}

  async def test_leaves_an_out_of_range_account_unresolved_so_the_step_blocks(self, session: AsyncSession) -> None:
    [mapping] = suggest_mappings([{"number": "9100", "name": "Internt konto"}], await build_mapping_targets(session, str(uuid4())))
    assert mapping["targetAccount"] == ""
    assert not is_valid_bas_range("9100")
    assert validate_mappings([mapping]) == {"valid": False, "unmappedAccounts": ["9100"], "lowConfidenceAccounts": []}

  async def test_prefers_the_companys_own_row(self, session: AsyncSession, user: User, company: UUID) -> None:
    await add_account(session, company, user, "4599", "Eget namn", 4)
    [mapping] = suggest_mappings([{"number": "4599", "name": "Justering inköp"}], await build_mapping_targets(session, str(company)))
    assert (mapping["targetAccount"], mapping["targetName"], mapping["matchType"]) == ("4599", "Eget namn", "exact")


class TestSuggestMappings:
  """What the routes above do not reach of account-mapper.ts; its own suite is import_export.api.06's."""

  BAS = [
    {"account_number": "1930", "account_name": "Företagskonto"},
    {"account_number": "2640", "account_name": "Ingående moms"},
    {"account_number": "2641", "account_name": "Debiterad ingående moms"},
  ]

  def test_redirects_a_group_header_to_its_posting_account(self) -> None:
    [mapping] = suggest_mappings([{"number": "2640", "name": "Moms"}], self.BAS)
    assert (mapping["targetAccount"], mapping["targetName"], mapping["matchType"]) == ("2641", "Debiterad ingående moms", "exact")
    assert is_group_header_redirect("2640", "2641")
    [unredirected] = suggest_mappings([{"number": "2640", "name": "Moms"}], self.BAS[:2])
    assert unredirected["targetAccount"] == "2640"

  def test_a_saved_choice_keeps_its_target_and_takes_the_files_current_name(self) -> None:
    saved = [{"source_account": "3541", "source_name": "Gammalt namn", "target_account": "1930", "confidence": 1, "match_type": "manual"}]
    [mapping] = suggest_mappings([{"number": "3541", "name": "Nytt namn"}], self.BAS, saved)
    assert (mapping["sourceName"], mapping["targetAccount"], mapping["targetName"], mapping["isOverride"]) == ("Nytt namn", "1930", "Företagskonto", True)
    assert suggest_mappings([{"number": "3541", "name": ""}], self.BAS, saved)[0]["sourceName"] == "Gammalt namn"

  def test_lists_the_least_certain_first(self) -> None:
    found = suggest_mappings([{"number": n, "name": n} for n in ("1930", "9100", "1241")], self.BAS)
    assert [mapping["sourceAccount"] for mapping in found] == ["9100", "1241", "1930"]
    assert mappings_to_map(found) == {"1241": "1241", "1930": "1930"}

  def test_only_a_four_digit_number_below_1000_is_a_system_account(self) -> None:
    assert [is_system_account(n) for n in ("0099", "1000", "099", "00999")] == [True, False, False, False]
