"""Port of src/lib/company/__tests__/org-number-rule.test.ts (14 cases) and the resolveOrgNumberChange cases of
org-number.test.ts (4 of 20; the rest is tenancy.api.06's), ported early by tenancy.delta.07 with the rule. The table
mock of resolveOrgNumberChange becomes a companies row; whether the row was read is seen on the session's statements.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.invariants.org_number import normalize_org_number
from api.companies.org_number import OrgNumberReadFailed, resolve_org_number_change
from api.companies.org_number_rule import NewOrgNumberCheck, OrgNumberChange, check_new_org_number, decide_org_number_change, locked_org_number
from api.models.user import User
from api.tests.tenancy.conftest import make_company
from api.tests.tenancy.owner_fakes import owner_fakes  # noqa: F401 - fixture
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.usefixtures("owner_fakes")

# 556012-5790 and 202100-5489: legal persons (third digit 2 or more), valid check digit. 121212-1212: Skatteverket's
# test personnummer, valid check digit.
AB = "5560125790"
AB_OTHER = "2021005489"
PNR = "1212121212"
AB_BAD_CHECK = "5560125791"


def ok(value: str) -> NewOrgNumberCheck:
  return NewOrgNumberCheck(ok=True, value=value)


def no(code: str) -> NewOrgNumberCheck:
  return NewOrgNumberCheck(ok=False, code=code)  # type: ignore[arg-type]


UNCHANGED = OrgNumberChange(kind="unchanged")


def fill(value: str) -> OrgNumberChange:
  return OrgNumberChange(kind="fill", value=value)


def refused(code: str) -> OrgNumberChange:
  return OrgNumberChange(kind="refused", code=code)  # type: ignore[arg-type]


class TestAStoredNumberIsValidByNormalizeOrgNumber:
  def test_reads_a_valid_number_in_any_stored_form_as_ten_digits(self) -> None:
    assert normalize_org_number("5560125790") == AB
    assert normalize_org_number("556012-5790") == AB
    assert normalize_org_number("16556012-5790") == AB
    assert normalize_org_number("19121212-1212") == PNR

  def test_is_null_for_empty_unshaped_a_vat_number_or_a_wrong_check_digit(self) -> None:
    for value in (None, "", "saknas", "12345", "556012579001", AB_BAD_CHECK):
      assert normalize_org_number(value) is None


class TestLockedOrgNumber:
  def test_is_the_valid_number_on_either_stored_copy_the_settings_copy_first(self) -> None:
    assert locked_org_number(AB, None) == AB
    assert locked_org_number("", AB) == AB
    assert locked_org_number(AB_BAD_CHECK, AB) == AB
    assert locked_org_number(AB, AB_OTHER) == AB
    assert locked_org_number(AB_BAD_CHECK, "") is None
    assert locked_org_number(None, None) is None


class TestCheckNewOrgNumber:
  def test_takes_a_legal_persons_number_for_an_aktiebolag_in_10_or_12_digits_with_or_without_separator(self) -> None:
    assert check_new_org_number("556012-5790", "aktiebolag") == ok(AB)
    assert check_new_org_number("165560125790", "aktiebolag") == ok(AB)
    assert check_new_org_number("202100-5489", "ideell_forening") == ok(AB_OTHER)
    assert check_new_org_number(AB, "ekonomisk_forening") == ok(AB)

  def test_takes_the_owners_personnummer_for_an_enskild_firma_with_or_without_century(self) -> None:
    assert check_new_org_number("121212-1212", "enskild_firma") == ok(PNR)
    assert check_new_org_number("19121212-1212", "enskild_firma") == ok(PNR)

  def test_refuses_a_wrong_check_digit_and_what_is_no_swedish_org_number(self) -> None:
    assert check_new_org_number(AB_BAD_CHECK, "aktiebolag") == no("SETTINGS_ORG_NUMBER_INVALID")
    assert check_new_org_number("1212121213", "enskild_firma") == no("SETTINGS_ORG_NUMBER_INVALID")
    assert check_new_org_number("556012579001", "aktiebolag") == no("SETTINGS_ORG_NUMBER_INVALID")
    assert check_new_org_number("", "aktiebolag") == no("SETTINGS_ORG_NUMBER_INVALID")

  def test_refuses_a_number_that_does_not_fit_the_legal_form(self) -> None:
    assert check_new_org_number(PNR, "aktiebolag") == no("SETTINGS_ORG_NUMBER_LEGAL_ENTITY_REQUIRED")
    assert check_new_org_number(PNR, "ideell_forening") == no("SETTINGS_ORG_NUMBER_LEGAL_ENTITY_REQUIRED")
    assert check_new_org_number(AB, "enskild_firma") == no("SETTINGS_ORG_NUMBER_PERSONNUMMER_REQUIRED")

  def test_skips_the_form_check_when_the_legal_form_is_unknown(self) -> None:
    assert check_new_org_number(PNR, None) == ok(PNR)
    assert check_new_org_number(AB, None) == ok(AB)


def decide(incoming: str | None, stored_settings: str | None, stored_company: str | None = None, entity_type: Any = "aktiebolag") -> OrgNumberChange:
  return decide_org_number_change(incoming=incoming, stored_settings=stored_settings, stored_company=stored_company, entity_type=entity_type)


class TestDecideOrgNumberChange:
  def test_empty_a_valid_number_is_filled_in_as_ten_digits(self) -> None:
    assert decide("556012-5790", None) == fill(AB)
    assert decide("556012-5790", "") == fill(AB)
    assert decide("19121212-1212", None, None, "enskild_firma") == fill(PNR)

  def test_valid_stored_a_different_number_is_refused_the_same_number_in_another_form_is_no_change(self) -> None:
    assert decide(AB_OTHER, AB) == refused("SETTINGS_ORG_NUMBER_LOCKED")
    assert decide("", AB) == refused("SETTINGS_ORG_NUMBER_LOCKED")
    assert decide("165560125790", "556012-5790") == UNCHANGED

  def test_a_valid_number_on_the_company_row_locks_the_field_as_well(self) -> None:
    assert decide(AB_OTHER, "", AB) == refused("SETTINGS_ORG_NUMBER_LOCKED")
    assert decide(AB, AB_BAD_CHECK, AB) == UNCHANGED

  def test_invalid_stored_fixable_with_a_valid_number(self) -> None:
    assert decide(AB, AB_BAD_CHECK) == fill(AB)
    assert decide(AB, "saknas", "12345") == fill(AB)

  def test_a_wrong_check_digit_or_the_wrong_form_is_refused_even_when_nothing_is_stored(self) -> None:
    assert decide(AB_BAD_CHECK, None) == refused("SETTINGS_ORG_NUMBER_INVALID")
    assert decide(PNR, None) == refused("SETTINGS_ORG_NUMBER_LEGAL_ENTITY_REQUIRED")
    assert decide(AB, None, None, "enskild_firma") == refused("SETTINGS_ORG_NUMBER_PERSONNUMMER_REQUIRED")

  def test_the_form_sending_the_stored_value_back_is_no_change_whatever_that_value_is(self) -> None:
    assert decide(AB_BAD_CHECK, AB_BAD_CHECK) == UNCHANGED
    assert decide(" saknas ", "saknas") == UNCHANGED
    assert decide("", None) == UNCHANGED
    assert decide(None, "") == UNCHANGED


@pytest.mark.asyncio
class TestResolveOrgNumberChange:
  async def company_row(self, session: AsyncSession, user: User, org: str | None, entity_type: str = "aktiebolag") -> UUID:
    company_id = await make_company(session, user, entity_type=entity_type)
    await session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": org, "c": company_id})
    return company_id

  @pytest.fixture
  def company_reads(self, session: AsyncSession) -> Any:
    reads: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
      if "FROM companies" in statement:
        reads.append(statement)

    engine = session.bind.sync_engine  # type: ignore[union-attr]
    event.listen(engine, "before_cursor_execute", record)
    yield reads
    event.remove(engine, "before_cursor_execute", record)

  async def test_decides_from_the_settings_copy_alone_when_it_is_valid_or_unchanged_without_reading_the_company_row(
    self, session: AsyncSession, user: User, company_reads: list[str]
  ) -> None:
    company_id = await self.company_row(session, user, None)
    company_reads.clear()
    assert await resolve_org_number_change(session, company_id, "2021005489", {"org_number": "5560125790"}) == refused("SETTINGS_ORG_NUMBER_LOCKED")
    assert await resolve_org_number_change(session, company_id, "saknas", {"org_number": "saknas"}) == UNCHANGED
    assert company_reads == []

  async def test_reads_the_company_row_when_the_settings_copy_is_empty_or_invalid_its_valid_number_locks_too(
    self, session: AsyncSession, user: User, company_reads: list[str]
  ) -> None:
    company_id = await self.company_row(session, user, "556012-5790")
    company_reads.clear()
    assert await resolve_org_number_change(session, company_id, "2021005489", {"org_number": ""}) == refused("SETTINGS_ORG_NUMBER_LOCKED")
    assert len(company_reads) == 1

  async def test_fills_in_when_neither_copy_is_valid_checked_against_the_company_rows_legal_form_when_the_settings_have_none(
    self, session: AsyncSession, user: User
  ) -> None:
    company_id = await self.company_row(session, user, None)
    assert await resolve_org_number_change(session, company_id, "556012-5790", {"org_number": None}) == fill(AB)
    company_id = await self.company_row(session, user, "", "enskild_firma")
    assert await resolve_org_number_change(session, company_id, "556012-5790", {"org_number": None, "entity_type": None}) == refused(
      "SETTINGS_ORG_NUMBER_PERSONNUMMER_REQUIRED"
    )

  async def test_fails_closed_when_the_company_row_cannot_be_read(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    failure = OperationalError("SELECT", {}, Exception("boom"))

    async def failing(*_: Any, **__: Any) -> Any:
      raise failure

    monkeypatch.setattr(session, "execute", failing)
    result = await resolve_org_number_change(session, uuid4(), "5560125790", {"org_number": ""})
    assert isinstance(result, OrgNumberReadFailed)
    assert result.kind == "error"
    assert result.error is failure
