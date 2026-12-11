"""Port of src/lib/company/__tests__/registered-office.test.ts (15 cases).

SCB is parties' (stubs): its config and client are replaced as the TS mocked them. The Volvo fixture row mapped by
parties' factsFromScbCompany is given as the facts that mapping yields for the seat and the postal address (a split
row: post to MÖLNDAL, säte Göteborg). fillRegisteredOfficeFromRegistry runs over company_settings rows; the TS's
asserted filters (the company id, the guard on the value read) are asserted by what the write does.
"""

import asyncio
from typing import Any
from uuid import UUID

import pytest
from api.companies.registered_office import (
  RegisteredOfficeFill,
  fill_registered_office_from_registry,
  registered_office_from_registry,
  registered_office_from_scb_facts,
)
from api.models.user import User
from api.parties import service as parties_service
from api.parties.service import ScbFact, ScbLookupResult
from api.tests.banking.conftest import refuse
from api.tests.tenancy.conftest import make_company
from api.tests.tenancy.owner_fakes import owner_fakes  # noqa: F401 - fixture
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("owner_fakes")]

POSTAL = ScbFact(field="postal_address", value={"street": "Box 1", "co": None, "postal_code": "40508", "city": "MÖLNDAL"})
SEAT = ScbFact(field="seat", value={"municipality_code": "1480", "county_code": "14", "municipality": "Göteborg", "county": "Västra Götalands län"})
SPLIT_FACTS = [POSTAL, SEAT]


class Scb:
  def __init__(self) -> None:
    self.configured = True
    self.calls: list[str] = []
    self.result: Any = ScbLookupResult(found=True, facts=SPLIT_FACTS)
    self.meanwhile: Any = None


@pytest.fixture
def scb(monkeypatch: pytest.MonkeyPatch) -> Scb:
  seam = Scb()

  async def lookup(org_number: str, *, timeout_ms: int) -> ScbLookupResult:
    seam.calls.append(org_number)
    if isinstance(seam.result, Exception):
      raise seam.result
    if seam.result == "hang":
      await asyncio.Event().wait()
    if seam.meanwhile is not None:
      await seam.meanwhile()
    return seam.result

  monkeypatch.setattr(parties_service, "is_scb_configured", lambda: seam.configured)
  monkeypatch.setattr(parties_service, "scb_lookup_by_org_number", lookup)
  return seam


class TestRegisteredOfficeFromScbFacts:
  async def test_reads_scbs_sateskommun_not_the_postal_town(self) -> None:
    assert registered_office_from_scb_facts(SPLIT_FACTS) == "Göteborg"

  async def test_is_null_when_scb_gave_no_seat_even_with_a_postal_town(self) -> None:
    assert registered_office_from_scb_facts([POSTAL]) is None


class TestRegisteredOfficeFromRegistry:
  async def test_returns_the_seat_municipality_for_a_legal_person(self, scb: Scb) -> None:
    assert await registered_office_from_registry("5560125790") == "Göteborg"
    assert scb.calls == ["5560125790"]

  async def test_never_asks_scb_about_a_personnummer(self, scb: Scb) -> None:
    assert await registered_office_from_registry("8501011234") is None
    assert scb.calls == []

  async def test_is_null_without_an_org_number_or_without_scb_credentials(self, scb: Scb) -> None:
    assert await registered_office_from_registry(None) is None
    scb.configured = False
    assert await registered_office_from_registry("5560125790") is None
    assert scb.calls == []

  async def test_is_null_when_scb_has_no_row_for_the_number(self, scb: Scb) -> None:
    scb.result = ScbLookupResult(found=False, facts=[])
    assert await registered_office_from_registry("5560125790") is None

  async def test_is_null_not_a_throw_when_the_lookup_fails(self, scb: Scb) -> None:
    scb.result = parties_service.ScbApiError("SCB svarade 500", 500)
    assert await registered_office_from_registry("5560125790") is None

  async def test_gives_up_at_the_deadline_so_company_creation_is_never_held_up(self, scb: Scb) -> None:
    scb.result = "hang"
    assert await registered_office_from_registry("5560125790", deadline_ms=50) is None


async def company_with_settings(session: AsyncSession, user: User, registered_office: str | None, org_number: str | None) -> UUID:
  company_id = await make_company(session, user)
  await session.execute(
    text("INSERT INTO company_settings (company_id, registered_office, org_number) VALUES (:c, :r, :o)"),
    {"c": company_id, "r": registered_office, "o": org_number},
  )
  return company_id


async def stored_office(session: AsyncSession, company_id: UUID) -> str | None:
  return (await session.execute(text("SELECT registered_office FROM company_settings WHERE company_id = :c"), {"c": company_id})).scalar_one()


class TestFillRegisteredOfficeFromRegistry:
  async def test_stores_the_register_sate_for_a_company_that_has_none_guarded_on_the_empty_value_it_read(
    self, session: AsyncSession, user: User, scb: Scb
  ) -> None:
    company_id = await company_with_settings(session, user, None, "556012-5790")
    # Another company's empty säte is left alone: both the read and the write name the company.
    other = await company_with_settings(session, user, None, "5560125790")
    assert await fill_registered_office_from_registry(session, company_id) == RegisteredOfficeFill("filled", "Göteborg")
    assert scb.calls == ["556012-5790"]
    assert await stored_office(session, company_id) == "Göteborg"
    assert await stored_office(session, other) is None

  async def test_treats_a_whitespace_only_sate_as_none_and_guards_the_write_on_that_exact_value(self, session: AsyncSession, user: User, scb: Scb) -> None:
    company_id = await company_with_settings(session, user, "  ", "5560125790")
    assert await fill_registered_office_from_registry(session, company_id) == RegisteredOfficeFill("filled", "Göteborg")
    assert await stored_office(session, company_id) == "Göteborg"

  async def test_gives_the_register_no_longer_than_the_caller_allows_and_stores_nothing_when_it_has_not_answered(
    self, session: AsyncSession, user: User, scb: Scb
  ) -> None:
    scb.result = "hang"
    company_id = await company_with_settings(session, user, None, "5560125790")
    assert await fill_registered_office_from_registry(session, company_id, deadline_ms=50) == RegisteredOfficeFill("not_found")
    assert await stored_office(session, company_id) is None

  async def test_never_asks_the_register_or_writes_when_the_company_has_a_sate(self, session: AsyncSession, user: User, scb: Scb) -> None:
    company_id = await company_with_settings(session, user, " Stockholm ", "5560125790")
    assert await fill_registered_office_from_registry(session, company_id) == RegisteredOfficeFill("present", "Stockholm")
    assert scb.calls == []
    assert await stored_office(session, company_id) == " Stockholm "

  async def test_is_not_found_with_nothing_written_when_the_register_has_no_sate_to_give(self, session: AsyncSession, user: User, scb: Scb) -> None:
    # No settings row.
    assert await fill_registered_office_from_registry(session, await make_company(session, user)) == RegisteredOfficeFill("not_found")
    assert scb.calls == []

    # An enskild firma: its org number is a personnummer, which never reaches the register.
    sole_trader = await company_with_settings(session, user, None, "8501011234")
    assert await fill_registered_office_from_registry(session, sole_trader) == RegisteredOfficeFill("not_found")
    assert scb.calls == []

    # The register has no row for the number.
    scb.result = ScbLookupResult(found=False, facts=[])
    company_id = await company_with_settings(session, user, None, "5560125790")
    assert await fill_registered_office_from_registry(session, company_id) == RegisteredOfficeFill("not_found")
    assert await stored_office(session, company_id) is None

  async def test_is_not_saved_when_the_write_changed_no_row_a_sate_arrived_meanwhile(self, session: AsyncSession, user: User, scb: Scb) -> None:
    company_id = await company_with_settings(session, user, None, "5560125790")

    async def typed_in() -> None:
      await session.execute(text("UPDATE company_settings SET registered_office = 'Malmö' WHERE company_id = :c"), {"c": company_id})

    scb.meanwhile = typed_in
    assert await fill_registered_office_from_registry(session, company_id) == RegisteredOfficeFill("not_saved")
    assert await stored_office(session, company_id) == "Malmö"

  async def test_throws_when_the_settings_cannot_be_read_or_written_so_the_route_answers_an_error(self, session: AsyncSession, user: User, scb: Scb) -> None:
    company_id = await company_with_settings(session, user, None, "5560125790")
    async with refuse(session, "company_settings", message="write refused"):
      with pytest.raises(RuntimeError, match="write refused"):
        await fill_registered_office_from_registry(session, company_id)

    await session.execute(text("ALTER TABLE company_settings RENAME TO company_settings_unavailable"))
    with pytest.raises(RuntimeError, match="Failed to read the company's registered office"):
      await fill_registered_office_from_registry(session, company_id)
