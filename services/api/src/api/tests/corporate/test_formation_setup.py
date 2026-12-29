"""run_formation_setup on real Postgres, from the stored answers to the company, its registers, voucher and documents (src/lib/formation/setup.ts
has no TS test of its own; its input check is covered in test_formation.py)."""

from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping.documents_bucket import LocalDocumentsBucket
from api.corporate.formation import setup
from api.corporate.formation.store import create_formation, mark_submitted
from api.models.corporate import CompanyFormation, CompanyFormationStatus
from api.models.user import User
from api.settings import settings
from api.tests.bookkeeping.conftest import error_code
from api.tests.corporate.test_formation_documents import duo, person
from api.tests.reconciliation.conftest import bucket as bucket
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("bucket")]

BODY = {
  "org_number": "559538-6219",
  "company_name": "Testbolaget Nord AB",
  "registration_date": "2026-12-03",
  "beneficial_owners_confirmed": True,
}
PARTIES = [
  person("a", "Anna Ägare", "195001182046", 300, "ledamot", "ordforande", "vd"),
  person("b", "Bo Bolagsman", "201212121212", 200, "ledamot"),
  person("c", "Cecilia Suppleant", "199001011239", 0, "suppleant"),
]


@pytest_asyncio.fixture
async def formation(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> CompanyFormation:
  """Two founders and an auditor, the deed signed on 21 November."""
  monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", "a" * 64)
  monkeypatch.setattr(settings, "FORMATION_SHAREHOLDER_AGREEMENT_ENABLED", "")
  answers = {**duo(), "parties": PARTIES, "auditor": {"has": True, "name": "Rut Revisor"}, "companyEmail": ""}
  created = await create_formation(session, user.id, answers)
  await _started_before_registration(session, created)
  return await mark_submitted(session, user.id, str(created.id), "2026-11-21")


async def _started_before_registration(session: AsyncSession, formation: CompanyFormation) -> None:
  await session.execute(text("UPDATE company_formations SET created_at = '2026-11-20T10:00:00Z' WHERE id = :id"), {"id": formation.id})
  await session.refresh(formation)


async def stored(session: AsyncSession) -> CompanyFormation:
  """The user's formation as the request left it."""
  return (await session.execute(select(CompanyFormation).execution_options(populate_existing=True))).scalar_one()


class Books:
  """What the setup left in the company."""

  def __init__(self, session: AsyncSession, company_id: str) -> None:
    self.session, self.company_id = session, UUID(company_id)

  async def rows(self, sql: str) -> list[Any]:
    return [tuple(row) for row in await self.session.execute(text(sql), {"c": self.company_id})]


async def test_sets_the_company_up_from_the_answers(
  client: httpx.AsyncClient, session: AsyncSession, user: User, formation: CompanyFormation, bucket: LocalDocumentsBucket
) -> None:
  res = await client.post(f"/formation/{formation.id}/setup", json=BODY)
  assert res.status_code == 200, res.text
  books = Books(session, res.json()["data"]["company_id"])

  assert await books.rows("SELECT name, entity_type, org_number, bolaget_registers_enabled FROM companies WHERE id = :c") == [
    ("Testbolaget Nord AB", "aktiebolag", "5595386219", True)
  ]
  assert await books.rows("SELECT user_id, role FROM company_members WHERE company_id = :c") == [(user.id, "owner")]
  assert await books.rows("SELECT aktiekapital, antal_aktier, vat_registered, f_skatt, city FROM company_settings WHERE company_id = :c") == [
    (25_000, 500, False, False, "Stockholm")
  ]
  assert await books.rows("SELECT period_start::text, period_end::text FROM fiscal_periods WHERE company_id = :c") == [("2026-12-03", "2026-12-31")]
  assert (await session.execute(text("SELECT active_company_id FROM user_preferences WHERE user_id = :u"), {"u": user.id})).scalar_one() == books.company_id

  assert await books.rows("""
    SELECT p.display_name, e.kind, e.event_date::text, e.range_start, e.range_end, e.price_total
    FROM share_register_events e JOIN parties p ON p.id = e.to_party_id WHERE e.company_id = :c AND e.kind = 'bildande' ORDER BY e.event_number
  """) == [("Anna Ägare", "bildande", "2026-11-21", 1, 300, 15_000), ("Bo Bolagsman", "bildande", "2026-11-21", 301, 500, 10_000)]
  assert await books.rows("SELECT personnummer_masked IS NOT NULL, count(*) FROM party_person_private WHERE company_id = :c GROUP BY 1") == [(True, 3)]
  roles = await books.rows(
    "SELECT p.display_name, r.role FROM company_roles r JOIN parties p ON p.id = r.party_id WHERE r.company_id = :c AND r.valid_from = '2026-12-03'"
  )
  assert sorted(roles) == [
    ("Anna Ägare", "styrelseledamot"),
    ("Anna Ägare", "styrelseordforande"),
    ("Anna Ägare", "vd"),
    ("Anna Ägare", "verklig_huvudman"),
    ("Bo Bolagsman", "styrelseledamot"),
    ("Bo Bolagsman", "verklig_huvudman"),
    ("Cecilia Suppleant", "styrelsesuppleant"),
    ("Rut Revisor", "revisor"),
  ]
  assert await books.rows("SELECT rule_text FROM company_signatory_rules WHERE company_id = :c AND valid_to IS NULL") == [
    ("Bolagets firma tecknas av styrelsen. Firman tecknas även av två styrelseledamöter i förening.",)
  ]
  ((owners, checked),) = await books.rows("SELECT owners, family_aggregation_checked FROM beneficial_owner_assessments WHERE company_id = :c")
  assert [(o["name"], o["extent"], o["control"]) for o in owners] == [("Anna Ägare", "60 %", "votes"), ("Bo Bolagsman", "40 %", "votes")]
  assert checked is True
  assert await books.rows(
    "SELECT is_completed, status, completed_at::date::text FROM deadlines WHERE company_id = :c AND source_key LIKE 'bolaget:verklig-huvudman:%'"
  ) == [(True, "submitted", "2026-12-03")]

  assert await books.rows("""
    SELECT e.entry_date::text, e.status, l.account_number, l.debit_amount, l.credit_amount
    FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id WHERE e.company_id = :c ORDER BY l.account_number
  """) == [("2026-12-03", "posted", "1930", 25_000, 0), ("2026-12-03", "posted", "2081", 0, 25_000)]
  documents = await books.rows("SELECT id::text, file_name, storage_path FROM document_attachments WHERE company_id = :c ORDER BY file_name")
  assert [name for _, name, _ in documents] == ["aktiebok.pdf", "bolagsordning.pdf", "stiftelseurkund.pdf", "styrelseprotokoll.pdf"]

  after = await stored(session)
  assert (after.status, after.company_id) == (CompanyFormationStatus.SET_UP, books.company_id)
  assert after.setup_state["documents"] == {name.removesuffix(".pdf"): id_ for id_, name, _ in documents}

  # Again: the same company, nothing written twice.
  again = await client.post(f"/formation/{formation.id}/setup", json=BODY)
  assert again.json() == res.json()
  assert await books.rows("SELECT count(*) FROM journal_entries WHERE company_id = :c") == [(1,)]


async def test_a_retry_continues_where_a_failed_step_stopped(
  client: httpx.AsyncClient, session: AsyncSession, formation: CompanyFormation, monkeypatch: pytest.MonkeyPatch
) -> None:
  upload = setup.upload_document
  uploaded: list[str] = []

  async def second_upload_fails(*args: Any) -> Any:
    if len(uploaded) == 1:
      raise RuntimeError("Failed to upload document: storage is down")
    uploaded.append(args[3]["name"])
    return await upload(*args)

  monkeypatch.setattr(setup, "upload_document", second_upload_fails)
  assert (await client.post(f"/formation/{formation.id}/setup", json=BODY)).status_code == 500
  after = await stored(session)
  assert after.status == CompanyFormationStatus.SUBMITTED
  assert list(after.setup_state["documents"]) == ["bolagsordning"]
  assert after.setup_state["voucher"]
  books = Books(session, after.setup_state["companyId"])

  monkeypatch.setattr(setup, "upload_document", upload)
  res = await client.post(f"/formation/{formation.id}/setup", json=BODY)
  assert res.json() == {"data": {"company_id": str(books.company_id)}}
  assert await books.rows("""
    SELECT (SELECT count(*) FROM journal_entries WHERE company_id = :c),
      (SELECT count(*) FROM share_register_events WHERE company_id = :c AND kind = 'bildande'),
      (SELECT count(*) FROM company_roles WHERE company_id = :c), (SELECT count(*) FROM document_attachments WHERE company_id = :c)
  """) == [(1, 2, 8, 4)]


async def test_a_refused_step_leaves_nothing_of_its_own_and_answers_its_code(
  client: httpx.AsyncClient, session: AsyncSession, formation: CompanyFormation, monkeypatch: pytest.MonkeyPatch
) -> None:
  from api.tests.corporate.conftest import refused

  register = setup.register_share_event
  entries: list[int] = []

  async def second_founder_is_refused(ctx: Any, input_: Any, *, dry_run: bool) -> Any:
    entries.append(input_["share_count"])
    return await register(ctx, input_, dry_run=dry_run) if len(entries) == 1 else refused("SHARE_REGISTER_STALE")

  monkeypatch.setattr(setup, "register_share_event", second_founder_is_refused)
  res = await client.post(f"/formation/{formation.id}/setup", json=BODY)
  assert error_code(res) == "SHARE_REGISTER_STALE"
  after = await stored(session)
  assert "aktiebok" not in after.setup_state
  books = Books(session, after.setup_state["companyId"])
  assert await books.rows("SELECT count(*) FROM share_register_events WHERE company_id = :c") == [(0,)]


async def test_refuses_a_formation_that_is_not_there_or_not_complete(client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
  missing = await client.post("/formation/11111111-1111-4111-8111-111111111111/setup", json=BODY)
  assert (missing.status_code, error_code(missing)) == (404, "FORMATION_NOT_FOUND")
  draft = await create_formation(session, user.id, {**duo(), "seat": ""})
  await _started_before_registration(session, draft)
  res = await client.post(f"/formation/{draft.id}/setup", json=BODY)
  assert (res.status_code, error_code(res)) == (422, "FORMATION_INCOMPLETE")
  assert (await stored(session)).company_id is None


async def test_saves_the_register_people_without_numbers_when_there_is_no_key(
  client: httpx.AsyncClient, session: AsyncSession, formation: CompanyFormation, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", "")
  res = await client.post(f"/formation/{formation.id}/setup", json=BODY)
  assert res.status_code == 200, res.text
  books = Books(session, res.json()["data"]["company_id"])
  assert await books.rows("SELECT count(*) FROM party_person_private WHERE company_id = :c") == [(0,)]
  assert await books.rows("SELECT count(*) FROM parties WHERE company_id = :c AND origin = 'bolaget'") == [(4,)]
