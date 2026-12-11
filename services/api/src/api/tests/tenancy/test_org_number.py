"""Port of src/lib/company/__tests__/org-number.test.ts (api.companies.org_number), against real Postgres.

The TS mocked company_settings and companies as one row each; here the rows are seeded. A copy the TS left undefined
is a NULL column (or no company_settings row), and a read is counted by the statements that reach the database. The
four resolveOrgNumberChange cases live in test_org_number_rule.py (tenancy.delta.07).
"""

from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.org_number import (
  StoredIdentity,
  company_identity_from,
  company_org_number,
  company_redovisare,
  effective_org_number,
  read_company_org_number,
)
from api.models.user import User
from api.tests.tenancy.conftest import make_company
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

UNSET: Any = object()


async def stored(session: AsyncSession, user: User, settings: Any = UNSET, company: Any = None, entity_type: str = "aktiebolag") -> UUID:
  """A company whose companies.org_number is `company` and whose company_settings row holds `settings` (no settings
  row when UNSET)."""
  company_id = await make_company(session, user, entity_type=entity_type, active=False)
  await session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": company, "c": company_id})
  if settings is not UNSET:
    await session.execute(text("INSERT INTO company_settings (company_id, org_number) VALUES (:c, :o)"), {"c": company_id, "o": settings})
  return company_id


@pytest.fixture
def tables(session: AsyncSession) -> Iterator[list[str]]:
  """The identity tables each statement read, in order."""
  read: list[str] = []

  def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
    for table in ("company_settings", "companies"):
      if f"FROM {table} " in statement:
        read.append(table)

  engine = session.bind.sync_engine  # type: ignore[union-attr]
  event.listen(engine, "before_cursor_execute", record)
  yield read
  event.remove(engine, "before_cursor_execute", record)


def failing_reads(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> OperationalError:
  failure = OperationalError("SELECT", {}, Exception("boom"))

  async def failing(*_: Any, **__: Any) -> Any:
    raise failure

  monkeypatch.setattr(session, "execute", failing)
  return failure


@pytest.mark.asyncio
class TestCompanyOrgNumber:
  async def org(self, session: AsyncSession, user: User, settings: Any = UNSET, company: Any = None) -> str | None:
    return await company_org_number(session, await stored(session, user, settings, company))

  async def test_reads_a_legal_entitys_number_as_ten_digits_with_or_without_its_separator_or_16_prefix(self, session: AsyncSession, user: User) -> None:
    assert await self.org(session, user, "5595386219") == "5595386219"
    assert await self.org(session, user, "559538-6219") == "5595386219"
    assert await self.org(session, user, "165595386219") == "5595386219"
    assert await self.org(session, user, "16559538-6219") == "5595386219"

  async def test_reads_an_enskild_firmas_personnummer_stored_with_its_century_19_or_20_as_the_ten_digits_the_bank_has(
    self, session: AsyncSession, user: User
  ) -> None:
    assert await self.org(session, user, "191212121212") == "1212121212"
    assert await self.org(session, user, "19121212-1212") == "1212121212"
    assert await self.org(session, user, "201212121212") == "1212121212"
    assert await self.org(session, user, "121212-1212") == "1212121212"

  async def test_refuses_what_is_no_organisationsnummer_too_short_a_vat_number_another_century_letters(self, session: AsyncSession, user: User) -> None:
    assert await self.org(session, user, "12345") is None
    assert await self.org(session, user, "11223344556") is None
    # 559538621901 is the number plus "01": its last ten digits are somebody else's identity.
    assert await self.org(session, user, "559538621901") is None
    assert await self.org(session, user, "991212121212") is None
    assert await self.org(session, user, "SE5595386219") is None
    assert await self.org(session, user, "saknas") is None

  async def test_takes_the_company_row_when_the_settings_hold_none_or_one_that_does_not_read_as_a_number(self, session: AsyncSession, user: User) -> None:
    assert await self.org(session, user, UNSET, "559538-6219") == "5595386219"
    assert await self.org(session, user, "", "5595386219") == "5595386219"
    assert await self.org(session, user, "12345", "191212121212") == "1212121212"
    # A usable settings value leads.
    assert await self.org(session, user, "5595386219", "5560125790") == "5595386219"

  async def test_is_null_when_neither_row_has_one(self, session: AsyncSession, user: User) -> None:
    assert await company_org_number(session, uuid4()) is None
    assert await self.org(session, user, None, None) is None
    assert await self.org(session, user, "", "") is None


class TestEffectiveOrgNumber:
  def test_lets_the_settings_copy_lead_as_written_so_a_stored_century_survives(self) -> None:
    assert effective_org_number("19800374-0118", "8003740118") == "19800374-0118"
    assert effective_org_number(" 556012-5790 ", "2021005489") == "556012-5790"

  def test_takes_the_company_copy_when_the_settings_hold_nothing_an_empty_string_or_no_number(self) -> None:
    assert effective_org_number(None, "5560125790") == "5560125790"
    assert effective_org_number("", "5560125790") == "5560125790"
    assert effective_org_number("   ", "5560125790") == "5560125790"
    assert effective_org_number("saknas", "5560125790") == "5560125790"

  def test_an_empty_company_copy_hides_nothing_either(self) -> None:
    assert effective_org_number("5560125790", "") == "5560125790"

  def test_keeps_a_value_that_reads_as_no_number_when_there_is_nothing_better_so_a_door_can_refuse_it_by_name(self) -> None:
    assert effective_org_number("12345", None) == "12345"
    assert effective_org_number(None, "12345") == "12345"
    assert effective_org_number("", "") is None
    assert effective_org_number(None, None) is None


@pytest.mark.asyncio
class TestReadCompanyOrgNumber:
  async def test_reads_the_company_row_only_when_the_settings_do_not_decide_it(self, session: AsyncSession, user: User, tables: list[str]) -> None:
    company_id = await stored(session, user, "5560125790")
    tables.clear()
    assert await read_company_org_number(session, company_id) == "5560125790"
    assert tables == ["company_settings"]

  async def test_does_not_call_a_failed_read_no_number(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    failure = failing_reads(session, monkeypatch)
    with pytest.raises(OperationalError) as raised:
      await read_company_org_number(session, uuid4())
    assert raised.value is failure
    with pytest.raises(OperationalError, match="boom"):
      await company_org_number(session, uuid4())


@pytest.mark.asyncio
class TestCompanyIdentityFrom:
  async def test_reads_no_company_row_when_the_settings_row_decides_both(self, session: AsyncSession, user: User, tables: list[str]) -> None:
    company_id = await stored(session, user, UNSET, "2021005489", "enskild_firma")
    tables.clear()
    identity = await company_identity_from(session, company_id, {"org_number": "5560125790", "entity_type": "aktiebolag"})
    assert identity == StoredIdentity(org_number="5560125790", entity_type="aktiebolag")
    assert tables == []

  async def test_lets_the_company_row_stand_in_for_a_settings_row_without_a_number_or_a_form(self, session: AsyncSession, user: User) -> None:
    company_id = await stored(session, user, UNSET, "556012-5790")
    expected = StoredIdentity(org_number="556012-5790", entity_type="aktiebolag")
    assert await company_identity_from(session, company_id, {"org_number": "", "entity_type": None}) == expected
    assert await company_identity_from(session, company_id, None) == expected

  async def test_does_not_call_a_failed_read_no_number(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    failing_reads(session, monkeypatch)
    with pytest.raises(OperationalError, match="boom"):
      await company_identity_from(session, uuid4(), None)


@pytest.mark.asyncio
class TestCompanyRedovisare:
  async def redovisare(self, session: AsyncSession, user: User, org: str | None, entity_type: str) -> str | None:
    return await company_redovisare(session, await stored(session, user, org, None, entity_type))

  # The enskild firma cases reach platform's to_redovisare12 at the pin, which expands the personnummer through
  # customers' expand_personnummer_to_12.
  @pytest.mark.needs_stub("api.customers.personal_number_shape.expand_personnummer_to_12")
  async def test_builds_the_filing_identity_from_the_number_and_the_legal_form(self, session: AsyncSession, user: User) -> None:
    assert await self.redovisare(session, user, "5560125790", "aktiebolag") == "165560125790"
    assert await self.redovisare(session, user, "800374-0118", "enskild_firma") == "198003740118"
    assert await self.redovisare(session, user, "198003740118", "enskild_firma") == "198003740118"

  async def test_is_null_without_a_number(self, session: AsyncSession, user: User) -> None:
    assert await self.redovisare(session, user, None, "aktiebolag") is None
