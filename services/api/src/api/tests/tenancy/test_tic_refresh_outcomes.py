"""Port of src/lib/company/__tests__/tic-refresh.test.ts (11 cases, new at f55bc8614): the Bolagsuppgifter fetch
follows the settings rule for the org number (lib/company/org-number-rule.ts; it used to overwrite both copies), and
why a fetch gave no fresh profile decides what the panel says.

The table mock becomes rows: company_settings and companies carry the stored numbers and legal form, company_members
the caller's role, and the writes are read back. ensureTicSnapshot and readTicPurposeSpent stay replaced as the TS
mocked them, on the names the service calls (agent.ensure_tic_snapshot, and read_tic_purpose_spent in
api.companies.tic_refresh). The 8 cases the old code fails are behind_pin on tic-refresh.ts until tenancy.delta.07's part that
brings it to the pin closes the row (the org number rule, the paused/unavailable outcomes and resumesOn).
"""

from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from api.agent import service as agent
from api.companies import tic_refresh
from api.models.user import User
from api.tests.fixtures.pg import insert_user
from api.tests.port_manifest import behind_pin
from api.tests.tenancy.conftest import make_company
from api.tests.tenancy.owner_fakes import owner_fakes  # noqa: F401 - fixture
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

AT_PIN = behind_pin("files", "src/lib/company/tic-refresh.ts", "the org number rule and the fetch outcomes (tenancy.delta.07)")

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("owner_fakes")]


class Budget(dict[str, Any]):
  """readTicPurposeSpent's answer, readable as a mapping or by attribute."""

  def __getattr__(self, name: str) -> Any:
    return self.get(name)


def budget(spent: bool) -> Budget:
  return Budget(spent=spent, resumes_on="2026-11-22", resumesOn="2026-11-22")


class Seams:
  def __init__(self) -> None:
    self.result: Any = SimpleNamespace(snapshot={"name": "Bolaget"}, source="fetched", reason=None)
    self.budget: Any = budget(False)
    self.fetches: list[Any] = []
    self.budget_reads: list[Any] = []


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Seams:
  s = Seams()

  async def ensure_tic_snapshot(*args: Any, **kwargs: Any) -> Any:
    s.fetches.append((args, kwargs))
    return s.result

  async def read_tic_purpose_spent(*args: Any, **kwargs: Any) -> Any:
    s.budget_reads.append(args or tuple(kwargs.values()))
    return s.budget

  monkeypatch.setattr(agent, "ensure_tic_snapshot", ensure_tic_snapshot)
  monkeypatch.setattr(tic_refresh, "read_tic_purpose_spent", read_tic_purpose_spent, raising=False)
  return s


async def stored(
  session: AsyncSession, user: User, settings: str | None, company: str | None, entity_type: str = "aktiebolag", role: str = "owner"
) -> tuple[UUID, UUID]:
  """A company with these stored numbers, and the caller who is a member in `role`."""
  company_id = await make_company(session, user, entity_type=entity_type)
  await session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": company, "c": company_id})
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, org_number, entity_type) VALUES (:c, :o, :e)
      ON CONFLICT (company_id) DO UPDATE SET org_number = EXCLUDED.org_number, entity_type = EXCLUDED.entity_type
    """),
    {"c": company_id, "o": settings, "e": entity_type},
  )
  if role == "owner":
    return company_id, user.id
  caller = await insert_user(session)
  await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, :r)"), {"c": company_id, "u": caller, "r": role})
  return company_id, caller


async def numbers(session: AsyncSession, company_id: UUID) -> tuple[str | None, str | None, Any]:
  row = (
    await session.execute(
      text("""
        SELECT cs.org_number AS settings, c.org_number AS company, c.tic_snapshot_fetched_at
        FROM companies c LEFT JOIN company_settings cs ON cs.company_id = c.id WHERE c.id = :c
      """),
      {"c": company_id},
    )
  ).one()
  return row.settings, row.company, row.tic_snapshot_fetched_at


async def refresh(session: AsyncSession, user_id: UUID, company_id: UUID, org: str) -> dict[str, Any]:
  return (await tic_refresh.refresh_company_profile(session, user_id, company_id, org)).to_wire()


class TestRefreshCompanyProfile:
  @AT_PIN
  async def test_refuses_another_number_when_the_company_has_a_valid_one_and_writes_nothing(self, session: AsyncSession, user: User, seams: Seams) -> None:
    company_id, caller = await stored(session, user, "556012-5790", "5560125790")
    await session.execute(text("UPDATE companies SET tic_snapshot_fetched_at = now() WHERE id = :c"), {"c": company_id})
    assert await refresh(session, caller, company_id, "202100-5489") == {"error": "org_number_locked"}
    settings, company, fetched_at = await numbers(session, company_id)
    assert (settings, company) == ("556012-5790", "5560125790")
    assert fetched_at is not None
    assert seams.fetches == []

  @AT_PIN
  async def test_refetches_with_the_companys_own_number_without_rewriting_it(self, session: AsyncSession, user: User, seams: Seams) -> None:
    company_id, caller = await stored(session, user, "556012-5790", "5560125790")
    await session.execute(text("UPDATE companies SET tic_snapshot_fetched_at = now() WHERE id = :c"), {"c": company_id})
    result = await refresh(session, caller, company_id, "5560125790")
    assert result["ok"] is True
    assert await numbers(session, company_id) == ("556012-5790", "5560125790", None)

  @AT_PIN
  async def test_gives_the_company_row_the_valid_settings_number_when_it_lacks_one(self, session: AsyncSession, user: User, seams: Seams) -> None:
    company_id, caller = await stored(session, user, "556012-5790", None)
    await refresh(session, caller, company_id, "556012-5790")
    assert await numbers(session, company_id) == ("556012-5790", "5560125790", None)

  async def test_fills_in_a_missing_number_on_both_copies(self, session: AsyncSession, user: User, seams: Seams) -> None:
    company_id, caller = await stored(session, user, None, None, "enskild_firma")
    result = await refresh(session, caller, company_id, "19121212-1212")
    assert result["ok"] is True
    assert await numbers(session, company_id) == ("1212121212", "1212121212", None)

  @AT_PIN
  async def test_says_a_member_could_not_fill_in_the_number_instead_of_fetching_as_if_it_was_saved(
    self, session: AsyncSession, user: User, seams: Seams
  ) -> None:
    company_id, caller = await stored(session, user, None, None, "enskild_firma", "member")
    assert await refresh(session, caller, company_id, "19121212-1212") == {"error": "persist_failed"}
    assert (await numbers(session, company_id))[0] is None
    assert seams.fetches == []

  @AT_PIN
  async def test_refuses_a_wrong_check_digit_an_invalid_stored_number_typed_back_and_the_wrong_legal_form(
    self, session: AsyncSession, user: User, seams: Seams
  ) -> None:
    company_id, caller = await stored(session, user, None, None)
    assert await refresh(session, caller, company_id, "556012-5791") == {"error": "org_number_invalid"}
    company_id, caller = await stored(session, user, "5560125791", "5560125791")
    assert await refresh(session, caller, company_id, "5560125791") == {"error": "org_number_invalid"}
    company_id, caller = await stored(session, user, None, None, "aktiebolag")
    assert await refresh(session, caller, company_id, "121212-1212") == {"error": "org_number_legal_entity_required"}
    company_id, caller = await stored(session, user, None, None, "enskild_firma")
    assert await refresh(session, caller, company_id, "556012-5790") == {"error": "org_number_personnummer_required"}
    assert seams.fetches == []


class TestRefreshCompanyProfileFetchOutcomes:
  async def test_says_not_found_only_when_tic_has_no_company_under_the_number(self, session: AsyncSession, user: User, seams: Seams) -> None:
    company_id, caller = await stored(session, user, "556012-5790", "5560125790")
    seams.result = SimpleNamespace(snapshot=None, source="fallback", reason="not_found")
    assert await refresh(session, caller, company_id, "5560125790") == {"error": "not_found"}
    assert seams.budget_reads == []

  @AT_PIN
  async def test_says_when_fetching_works_again_when_the_budget_is_spent(self, session: AsyncSession, user: User, seams: Seams) -> None:
    company_id, caller = await stored(session, user, "556012-5790", "5560125790")
    seams.result = SimpleNamespace(snapshot={"name": "Gammal"}, source="fallback", reason="unavailable")
    seams.budget = budget(True)
    assert await refresh(session, caller, company_id, "5560125790") == {"error": "paused", "resumesOn": "2026-11-22"}
    assert seams.budget_reads == [("refresh",)]

  @AT_PIN
  async def test_says_tic_is_not_answering_when_the_budget_is_not_the_reason_or_cannot_be_read(self, session: AsyncSession, user: User, seams: Seams) -> None:
    company_id, caller = await stored(session, user, "556012-5790", "5560125790")
    seams.result = SimpleNamespace(snapshot=None, source="fallback", reason="unavailable")
    assert await refresh(session, caller, company_id, "5560125790") == {"error": "unavailable"}
    seams.budget = None
    assert await refresh(session, caller, company_id, "5560125790") == {"error": "unavailable"}

  @AT_PIN
  async def test_returns_a_partial_profile_with_the_date_the_missing_parts_can_be_fetched(self, session: AsyncSession, user: User, seams: Seams) -> None:
    company_id, caller = await stored(session, user, "556012-5790", "5560125790")
    snapshot = {"companyName": "Bolaget", "statuses": [], "incompleteSections": ["statuses"]}
    seams.result = SimpleNamespace(snapshot=snapshot, source="fetched", reason=None)
    seams.budget = budget(True)
    result = await refresh(session, caller, company_id, "5560125790")
    assert {k: result.get(k) for k in ("ok", "snapshot", "resumesOn")} == {"ok": True, "snapshot": snapshot, "resumesOn": "2026-11-22"}

  async def test_does_not_read_the_budget_for_a_complete_profile(self, session: AsyncSession, user: User, seams: Seams) -> None:
    company_id, caller = await stored(session, user, "556012-5790", "5560125790")
    seams.result = SimpleNamespace(snapshot={"companyName": "Bolaget", "incompleteSections": []}, source="fetched", reason=None)
    result = await refresh(session, caller, company_id, "5560125790")
    assert result["ok"] is True
    assert "resumesOn" not in result
    assert seams.budget_reads == []
