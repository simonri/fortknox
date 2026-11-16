"""Port of src/lib/company/__tests__/registered-office.test.ts (8 cases).

SCB is parties' (stubs): its config and client are replaced as the TS mocked them. The Volvo fixture row mapped by
parties' factsFromScbCompany is given as the facts that mapping yields for the seat and the postal address (a split
row: post to MÖLNDAL, säte Göteborg).
"""

import asyncio
from typing import Any

import pytest
from api.companies.registered_office import registered_office_from_registry, registered_office_from_scb_facts
from api.parties import service as parties_service
from api.parties.service import ScbFact, ScbLookupResult
from api.tests.tenancy.owner_fakes import owner_fakes  # noqa: F401 - fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("owner_fakes")]

POSTAL = ScbFact(field="postal_address", value={"street": "Box 1", "co": None, "postal_code": "40508", "city": "MÖLNDAL"})
SEAT = ScbFact(field="seat", value={"municipality_code": "1480", "county_code": "14", "municipality": "Göteborg", "county": "Västra Götalands län"})
SPLIT_FACTS = [POSTAL, SEAT]


class Scb:
  def __init__(self) -> None:
    self.configured = True
    self.calls: list[str] = []
    self.result: Any = ScbLookupResult(found=True, facts=SPLIT_FACTS)


@pytest.fixture
def scb(monkeypatch: pytest.MonkeyPatch) -> Scb:
  seam = Scb()

  async def lookup(org_number: str, *, timeout_ms: int) -> ScbLookupResult:
    seam.calls.append(org_number)
    if isinstance(seam.result, Exception):
      raise seam.result
    if seam.result == "hang":
      await asyncio.Event().wait()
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
