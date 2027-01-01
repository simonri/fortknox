"""Hem's reads: the ports of src/app/(dashboard)/__tests__/home-invoicer-redirect.test.ts (2) and
hem-checklist-vat-deadline.test.ts (3), and what page.tsx and hem-sections.tsx decide besides, which Accounted does not
test. The database is real; what agent and onboarding still have to port is faked."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from api.agent import hem_inputs as agent_inputs
from api.agent import service as agent_service
from api.common.port_stub import PortStub
from api.integrations import skatteverket
from api.onboarding import hem_inputs as onboarding_inputs
from api.settings import settings
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry, insert_transaction, seed_company
from api.tests.workspace.conftest import anonymous, set_role, settings_row
from api.workspace.hem import HemService, latest_sweep
from api.workspace.hem_reads import HemReads
from api.workspace.repository import HemRepository
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 10, 28, 8, 0, tzinfo=UTC)
HEM_ROUTES = ("/hem", "/hem/notices", "/hem/checklist", "/hem/panes", "/hem/first-thing")


def hem(session: AsyncSession, tenant: Seeded, now: datetime = NOW) -> HemService:
  return HemService(session, tenant.company_id, tenant.user_id, now)


@pytest.fixture
def ai_reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
  reads = {
    "read_ai_connection": AsyncMock(return_value={"connected": False, "clients": []}),
    "read_first_task_client": AsyncMock(return_value=None),
  }
  for name, fake in reads.items():
    monkeypatch.setattr(onboarding_inputs, name, fake)
  reads["ombud"] = AsyncMock(return_value=False)
  monkeypatch.setattr(skatteverket, "has_skatteverket_ombud_read_access", reads["ombud"])
  return reads


async def insert_deadline(session: AsyncSession, tenant: Seeded, due: str, **columns: Any) -> None:
  values = {"title": "Momsdeklaration", "tax_deadline_type": "moms_quarterly", "is_completed": False, **columns}
  names = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  await session.execute(
    text(f"INSERT INTO deadlines (company_id, user_id, deadline_type, due_date, {names}) VALUES (:c, :u, 'tax', CAST(CAST(:due AS text) AS date), {params})"),
    {"c": tenant.company_id, "u": tenant.user_id, "due": due, **values},
  )


async def insert_bank_connection(session: AsyncSession, tenant: Seeded, sweep: dict[str, Any] | None = None) -> None:
  await session.execute(
    text(
      """INSERT INTO bank_connections (company_id, user_id, provider, bank_name, status, consent_expires, last_sie_sweep)
         VALUES (:c, :u, 'enable_banking', 'SEB', 'active', '2026-11-01T00:00:00Z', CAST(:s AS jsonb))"""
    ),
    {"c": tenant.company_id, "u": tenant.user_id, "s": json.dumps(sweep) if sweep else None},
  )


async def join_byra(session: AsyncSession, user_id: UUID, role: str, kind: str = "byra") -> None:
  team_id = uuid4()
  await session.execute(text("INSERT INTO teams (id, name, created_by, kind) VALUES (:t, 'Byrån', :u, :k)"), {"t": team_id, "u": user_id, "k": kind})
  await session.execute(
    text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, :r) ON CONFLICT (team_id, user_id) DO UPDATE SET role = EXCLUDED.role"),
    {"t": team_id, "u": user_id, "r": role},
  )


class TestHemForAnInvoicer:
  @pytest.mark.parametrize("url", HEM_ROUTES)
  async def test_is_refused_before_any_hem_read(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, ai_reads: dict[str, AsyncMock], monkeypatch: pytest.MonkeyPatch, url: str
  ) -> None:
    """The web's layout sends the role to /invoices before the page mounts (resolveDashboardShell); a request that
    comes anyway reads nothing."""
    await set_role(session, tenant, "invoicer")
    built = AsyncMock(side_effect=AssertionError("Hem read the company"))
    for name in ("byra_roles", "setup_settings", "skatteverket_connections", "first_posted_entry", "customer_count"):
      monkeypatch.setattr(HemRepository, name, built)
    response = await client.get(url)
    assert response.status_code == 403
    assert response.json()["error"]["details"]["code"] == "INVOICER_ROUTE_NOT_ALLOWED"
    built.assert_not_called()
    for fake in ai_reads.values():
      fake.assert_not_called()

  async def test_runs_the_hem_reads_as_before_for_every_other_role(self, client: httpx.AsyncClient, tenant: Seeded, ai_reads: dict[str, AsyncMock]) -> None:
    # The company has no settings row, so Hem ends at the onboarding gate, after its reads.
    response = await client.get("/hem")
    assert response.json() == {"data": {"redirect": "/onboarding"}}
    assert ai_reads["read_ai_connection"].await_args is not None
    assert ai_reads["read_ai_connection"].await_args.args[1] == tenant.user_id
    assert ai_reads["ombud"].await_args is not None
    assert ai_reads["ombud"].await_args.args[1] == tenant.company_id


class TestHemPage:
  @pytest.mark.parametrize("url", HEM_ROUTES)
  async def test_asks_for_a_signed_in_user(self, app: FastAPI, tenant: Seeded, url: str) -> None:
    assert (await anonymous(app, url)).status_code == 401

  async def test_answers_the_shells_facts(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, ai_reads: dict[str, AsyncMock]) -> None:
    await settings_row(session, tenant, onboarding_complete=True, vat_registered=True, moms_period="quarterly", initial_setup_path="fresh")
    ai_reads["read_ai_connection"].return_value = {"connected": True, "clients": ["claude"]}
    ai_reads["read_first_task_client"].return_value = "claude"
    ai_reads["ombud"].return_value = True
    assert (await client.get("/hem")).json()["data"] == {
      "redirect": None,
      "initialSetup": {"path": "fresh", "completedAt": None, "dismissedAt": None},
      "setupOpen": True,
      "vatRegistered": True,
      "momsPeriod": "quarterly",
      "hasSkatteverketConnected": True,
      "aiConnection": {"connected": True, "clients": ["claude"]},
      "firstTaskClient": "claude",
      "firstThingEnabled": False,
    }

  @pytest.mark.parametrize("column", ["initial_setup_completed_at", "initial_setup_dismissed_at"])
  async def test_a_completed_or_dismissed_setup_is_closed(self, session: AsyncSession, tenant: Seeded, ai_reads: dict[str, AsyncMock], column: str) -> None:
    await settings_row(session, tenant, onboarding_complete=True, **{column: NOW})
    assert (await hem(session, tenant).page(company_picked=False))["setupOpen"] is False

  @pytest.mark.parametrize(
    ("role", "kind", "picked", "onboarded", "redirect"),
    [
      ("owner", "byra", False, True, "/byra"),
      ("admin", "byra", False, True, "/byra"),
      ("owner", "byra", True, True, None),
      ("member", "byra", False, True, None),
      ("owner", "personal", False, True, None),
      # A company that never finished onboarding: the journey is a dead end for a byrå member who did not pick it.
      ("member", "byra", False, False, "/byra"),
      ("member", "byra", True, False, "/onboarding"),
    ],
  )
  async def test_where_a_byra_member_lands(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    tenant: Seeded,
    ai_reads: dict[str, AsyncMock],
    role: str,
    kind: str,
    picked: bool,
    onboarded: bool,
    redirect: str | None,
  ) -> None:
    await settings_row(session, tenant, onboarding_complete=onboarded)
    await join_byra(session, tenant.user_id, role, kind)
    response = await client.get("/hem", params={"company_picked": picked})
    assert response.json()["data"]["redirect"] == redirect

  async def test_a_failed_settings_read_is_an_error_not_a_company_without_onboarding(
    self, session: AsyncSession, tenant: Seeded, ai_reads: dict[str, AsyncMock], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(HemRepository, "setup_settings", AsyncMock(return_value=(None, "timeout")))
    with pytest.raises(RuntimeError, match="company_settings fetch failed: timeout"):
      await hem(session, tenant).page(company_picked=False)


class TestHemNotices:
  async def test_leaves_out_the_categories_that_have_their_own_place(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    categories = ["bank_connection_error", "skv_disconnected", "bank_switch_needed", "bank_connection_expiring", "other_account_hint"]
    fake = AsyncMock(return_value=[{"id": c, "category": c} for c in categories])
    monkeypatch.setattr(agent_inputs, "get_company_notices", fake)
    data = (await client.get("/hem/notices")).json()["data"]
    assert [n["category"] for n in data] == ["bank_connection_error", "other_account_hint"]


class TestHemChecklist:
  @pytest.mark.parametrize(
    ("instant", "yesterday", "today"),
    [
      (datetime(2026, 7, 1, 23, 30, tzinfo=UTC), "2026-07-01", "2026-07-02"),
      (datetime(2026, 1, 15, 23, 30, tzinfo=UTC), "2026-01-15", "2026-01-16"),
    ],
    ids=["summer", "winter"],
  )
  async def test_the_next_momsdeklaration_is_read_from_the_swedish_day(
    self, session: AsyncSession, tenant: Seeded, instant: datetime, yesterday: str, today: str
  ) -> None:
    """23:30 UTC is already the next day in Stockholm, in summer (UTC+2) and in winter (UTC+1) (accounted#18)."""
    await insert_deadline(session, tenant, yesterday, tax_period="a")
    await insert_deadline(session, tenant, today, tax_period="b")
    assert (await hem(session, tenant, instant).checklist())["nextVatDueDate"] == today

  async def test_only_an_open_momsdeklaration_counts(self, session: AsyncSession, tenant: Seeded) -> None:
    await insert_deadline(session, tenant, "2026-11-01", tax_period="a", is_completed=True)
    await insert_deadline(session, tenant, "2026-11-02", tax_period="b", dismissed_at=NOW)
    await insert_deadline(session, tenant, "2026-11-03", tax_deadline_type="arbetsgivardeklaration", tax_period="c")
    assert (await hem(session, tenant).checklist())["nextVatDueDate"] is None

  @pytest.mark.parametrize(("source", "counts"), [("file_upload", True), ("api", False)])
  async def test_a_document_a_person_put_in_counts_and_this_users_skipped_steps_are_read(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, source: str, counts: bool
  ) -> None:
    other = await seed_company(session)
    for owner, upload_source in ((tenant, source), (other, "file_upload")):
      await session.execute(
        text("""INSERT INTO document_attachments (company_id, user_id, storage_path, file_name, mime_type, file_size_bytes, sha256_hash, upload_source)
                VALUES (:c, :u, :p, 'k.pdf', 'application/pdf', 1, :h, :s)"""),
        {"c": owner.company_id, "u": owner.user_id, "p": f"{uuid4()}.pdf", "h": uuid4().hex * 2, "s": upload_source},
      )
    skipped = {"setup_skipped": {str(tenant.company_id): ["receipts", "books", "claude"], str(other.company_id): ["skatteverket"]}}
    await session.execute(text("UPDATE user_preferences SET ui_state = CAST(:s AS jsonb) WHERE user_id = :u"), {"s": json.dumps(skipped), "u": tenant.user_id})
    data = (await client.get("/hem/checklist")).json()["data"]
    assert data["hasInboxItems"] is counts
    # An unknown id is dropped: books never skips.
    assert data["skippedSteps"] == ["receipts", "claude"]

  async def test_an_empty_company_has_every_step_open(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    assert (await client.get("/hem/checklist")).json()["data"] == {
      "hasCustomers": False,
      "hasInvoices": False,
      "hasBankConnected": False,
      "hasSIEImport": False,
      "hasSkatteverketConnected": False,
      "hasInboxItems": False,
      "nextVatDueDate": None,
      "skippedSteps": [],
      "skvOmbudEnabled": False,
      "skvOmbudWaiting": False,
      "unfinishedConnect": None,
      "sieSweep": None,
    }

  async def test_the_latest_sweep_is_shown(self, session: AsyncSession, tenant: Seeded) -> None:
    await insert_bank_connection(session, tenant, {"auto_linked": 3, "suggested": 1, "ran_at": "2026-10-01T00:00:00Z"})
    await insert_bank_connection(session, tenant, {"auto_linked": 9, "ran_at": "2026-09-01T00:00:00Z"})
    data = await hem(session, tenant).checklist()
    assert data["hasBankConnected"] is True
    assert data["sieSweep"] == {"auto_linked": 3, "suggested": 1, "unmatched": 0, "errors": 0}
    # A tie keeps the first, and a sweep without a time is the oldest.
    first, second = {"auto_linked": 1}, {"auto_linked": 2}
    assert latest_sweep([None, first, second]) == {"auto_linked": 1, "suggested": 0, "unmatched": 0, "errors": 0}
    assert latest_sweep([None]) is None


class TestHemPanes:
  async def test_what_is_not_ported_reads_as_unread_never_as_all_done(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("get_worklist_counts", "list_expense_payouts_due", "list_missing_underlag_sample"):
      monkeypatch.setattr(agent_inputs, name, AsyncMock(side_effect=PortStub(name)))
    data = (await client.get("/hem/panes")).json()["data"]
    assert data["worklist"] is None
    assert data["expensePayouts"] == []
    assert data["missingUnderlag"] == {"total": 0, "sampled": 0, "top": None}

  async def test_each_list_is_read_once_and_handed_to_the_counts(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    lists = {
      "list_suggested_matches": [{"transaction_id": "t1"}, {"transaction_id": "t2", "allocations": [{"invoice_id": "i"}]}],
      "list_expense_payouts_due": [{"person": "p"}],
      "list_bank_switch_due": [{"id": "b"}],
      "list_supplier_payee_changes_due": [{"id": "s"}],
      "list_payments_failed_due": [{"supplier_invoice_id": "f"}],
      "list_documents_to_sign": [{"id": "d"}],
      "list_supplier_invoice_attests_due": [{"id": "a"}],
      "list_resume_items": [{"ref": "r"}],
      "list_missing_underlag_sample": {"total": 4, "sampled": 4, "top": None},
      "list_payments_verification_due": {"days_left": 3},
      "list_attested_to_pay_due": {"count": 2},
      "list_payments_to_sign_due": {"count": 1},
      "count_open_questions": 5,
      "get_worklist_counts": {"counts": {}, "total": 7},
    }
    fakes = {name: AsyncMock(return_value=value) for name, value in lists.items()}
    for name, fake in fakes.items():
      monkeypatch.setattr(agent_inputs, name, fake)
    shared = {"list_skattekonto_payment_due": {"amount": 100}, "list_open_suggestions": [{"id": "o"}], "load_grant_review": {"paused": False}}
    for name, value in shared.items():
      fakes[name] = AsyncMock(return_value=value)
      monkeypatch.setattr(agent_service, name, fakes[name])

    data = (await client.get("/hem/panes")).json()["data"]
    for name, fake in fakes.items():
      fake.assert_awaited_once()
      assert fake.await_args is not None
      assert fake.await_args.args[1] == tenant.company_id, name
    counted = fakes["get_worklist_counts"].await_args
    assert counted is not None
    assert counted.kwargs == {
      "suggested_matches": lists["list_suggested_matches"],
      "expense_payouts_due": lists["list_expense_payouts_due"],
      "skattekonto_payment_due": shared["list_skattekonto_payment_due"],
      "missing_underlag": lists["list_missing_underlag_sample"],
      "bank_switch_due": lists["list_bank_switch_due"],
      "payments_verification_due": lists["list_payments_verification_due"],
      "supplier_payee_changes_due": lists["list_supplier_payee_changes_due"],
      "payments_failed_due": lists["list_payments_failed_due"],
      "open_suggestions": shared["list_open_suggestions"],
      "documents_to_sign": lists["list_documents_to_sign"],
      "attested_to_pay_due": lists["list_attested_to_pay_due"],
      "payments_to_sign_due": lists["list_payments_to_sign_due"],
    }
    assert data["worklist"] == {"counts": {}, "total": 7}
    # Only the several-invoice payments get rows of their own.
    assert data["invoiceSets"] == [lists["list_suggested_matches"][1]]
    assert (data["attestsDue"], data["openQuestions"], data["resumeItems"]) == ([{"id": "a"}], 5, [{"ref": "r"}])

  @pytest.mark.parametrize(
    ("setup_open", "posted", "connected", "bank_row", "expected"),
    [
      (True, False, False, False, (True, False)),
      (True, True, False, False, (False, False)),
      (False, False, False, False, (False, True)),
      (False, False, False, True, (False, False)),
      (False, False, True, False, (False, False)),
      (False, True, False, False, (False, False)),
    ],
  )
  async def test_an_empty_list_says_why_it_is_empty(
    self, session: AsyncSession, tenant: Seeded, setup_open: bool, posted: bool, connected: bool, bank_row: bool, expected: tuple[bool, bool]
  ) -> None:
    if posted:
      await insert_posted_journal_entry(session, tenant, voucher_number=1)
    if connected:
      await insert_bank_connection(session, tenant)
    if bank_row:
      await insert_transaction(session, tenant.company_id, tenant.user_id)
    data = await hem(session, tenant).panes(view="hem", setup_open=setup_open, skatteverket_connected=False)
    assert (data["emptyLedger"], data["noBankFeed"]) == expected
    assert data["hasActiveBankConnection"] is connected

  async def test_a_failed_read_keeps_the_ordinary_copy(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HemRepository, "first_posted_entry", AsyncMock(return_value=(None, "timeout")))
    for setup_open in (True, False):
      data = await hem(session, tenant).panes(view="hem", setup_open=setup_open, skatteverket_connected=False)
      assert (data["emptyLedger"], data["noBankFeed"]) == (False, False)

  async def test_the_next_open_deadline_is_hems_alone(self, session: AsyncSession, tenant: Seeded) -> None:
    await insert_deadline(session, tenant, "2026-10-27", tax_period="a")
    await insert_deadline(session, tenant, "2026-10-28", tax_period="b", is_completed=True)
    await insert_deadline(session, tenant, "2026-10-29", tax_period="c", title="AGI")
    service = hem(session, tenant)
    on_hem = await service.panes(view="hem", setup_open=False, skatteverket_connected=False)
    assert on_hem["nextDeadline"] == {"title": "AGI", "due_date": "2026-10-29"}
    assert on_hem["todayIso"] == "2026-10-28"
    assert (await service.panes(view="borja", setup_open=False, skatteverket_connected=False))["nextDeadline"] is None

  @pytest.mark.parametrize(("setup_open", "connected", "waiting"), [(False, False, True), (True, False, False), (False, True, False)])
  async def test_the_skatteverket_chip_waits_only_where_it_is_shown(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch, setup_open: bool, connected: bool, waiting: bool
  ) -> None:
    monkeypatch.setattr(skatteverket, "is_skatteverket_ombud_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(skatteverket, "get_skatteverket_ombud_appointment", AsyncMock(return_value={"state": "waiting", "predatesOptIn": False}))
    data = await hem(session, tenant).panes(view="hem", setup_open=setup_open, skatteverket_connected=connected)
    assert (data["skvOmbudEnabled"], data["skvOmbudWaiting"]) == (True, waiting)


QUESTION = {"question_id": "q1", "question": "Vad gäller köpet?", "why": None, "options": []}


@pytest.fixture
def first_thing(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  """What onboarding.api.03 and agent still have to port, answering for a new company with rows to book."""
  onboarding: dict[str, Any] = {
    "is_hem_first_thing_enabled": Mock(return_value=True),
    "hem_first_thing_created_from": Mock(return_value=None),
    "is_new_company": Mock(return_value=True),
    "created_on_or_after": Mock(return_value=True),
    "pick_first_thing": Mock(return_value={"kind": "book_bank_rows", "lead": "bank", "after": [{"category": "inbox_document", "count": 4}]}),
    "walk_questions": Mock(return_value=[]),
    "load_ai_clients_bound_to": AsyncMock(return_value=["claude"]),
  }
  agent = {
    "get_worklist_counts": AsyncMock(return_value={"counts": {"book_transaction": 3, "pending_operations": 2}, "total": 5, "inboxHref": "/inkorg"}),
    "list_app_questions": AsyncMock(return_value=[QUESTION]),
    "has_answer_since": AsyncMock(return_value=True),
  }
  for owner, fakes in ((onboarding_inputs, onboarding), (agent_inputs, agent)):
    for name, fake in fakes.items():
      monkeypatch.setattr(owner, name, fake)
  return {**onboarding, **agent}


async def set_ui_state(session: AsyncSession, tenant: Seeded, state: dict[str, Any]) -> None:
  await session.execute(text("UPDATE user_preferences SET ui_state = CAST(:s AS jsonb) WHERE user_id = :u"), {"s": json.dumps(state), "u": tenant.user_id})


class TestHemFirstThing:
  """src/app/(dashboard)/hem-first-thing-section.tsx (Accounted does not test it)."""

  async def test_a_new_company_opens_on_its_first_thing(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, first_thing: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr("api.workspace.hem.is_extension_enabled", lambda extension: extension == "enable-banking")
    await insert_bank_connection(session, tenant)
    response = await client.get("/hem/first-thing?ai_client_connected=true")
    assert response.json() == {
      "data": {
        "view": "first_thing",
        "kind": "book_bank_rows",
        "lead": "bank",
        "after": [{"category": "inbox_document", "count": 4}],
        "clients": ["claude"],
        "inboxHref": "/inkorg",
        "proposals": 2,
        "readingAnswers": True,
      }
    }
    picked = first_thing["pick_first_thing"].call_args.kwargs
    created_at = picked.pop("company_created_at")
    assert (
      datetime.fromisoformat(created_at)
      == (await session.execute(text("SELECT created_at FROM companies WHERE id = :c"), {"c": tenant.company_id})).scalar_one()
    )
    assert picked.pop("today") == first_thing["is_new_company"].call_args.args[1]
    assert first_thing["is_new_company"].call_args.args[0] == created_at
    assert picked == {
      "in_rollout": True,
      "counts": {"book_transaction": 3, "pending_operations": 2},
      "has_bank_feed": True,
      "has_imported_books": False,
      "has_transactions": False,
      "closed": False,
      "can_write": True,
      "demo_company": False,
      "bank_connect_offered": True,
      "created_from": None,
    }

  async def test_an_answer_counts_as_being_read_for_fifteen_minutes(self, session: AsyncSession, tenant: Seeded, first_thing: dict[str, Any]) -> None:
    data = await hem(session, tenant).first_thing(ai_client_connected=False)
    assert first_thing["has_answer_since"].await_args.args[1:] == (tenant.company_id, NOW - timedelta(minutes=15))
    # Without a connected client nothing is read for one.
    assert data["clients"] == []
    first_thing["load_ai_clients_bound_to"].assert_not_called()

  @pytest.mark.parametrize(
    ("name", "answer"),
    [("is_hem_first_thing_enabled", False), ("is_new_company", False)],
  )
  async def test_an_older_company_or_a_person_outside_the_rollout_costs_no_read(
    self, session: AsyncSession, tenant: Seeded, first_thing: dict[str, Any], monkeypatch: pytest.MonkeyPatch, name: str, answer: bool
  ) -> None:
    monkeypatch.setattr(settings, "COMPANY_QUESTIONS_COMPANY_IDS", "*")
    first_thing[name].return_value = answer
    monkeypatch.setattr(HemRepository, "ui_state", AsyncMock(side_effect=AssertionError("read")))
    assert await hem(session, tenant).first_thing(ai_client_connected=True) == {"view": "hem"}
    first_thing["list_app_questions"].assert_not_called()
    first_thing["get_worklist_counts"].assert_not_called()

  @pytest.mark.parametrize("case", ["closed", "viewer", "demo", "created_before"])
  async def test_the_usual_hem_is_decided_before_the_worklist_is_read(
    self, session: AsyncSession, tenant: Seeded, first_thing: dict[str, Any], case: str
  ) -> None:
    if case == "closed":
      await set_ui_state(session, tenant, {"first_thing_closed": {str(tenant.company_id): "2026-10-27T08:00:00Z"}})
    elif case == "viewer":
      await set_role(session, tenant, "viewer")
    elif case == "demo":
      await settings_row(session, tenant, is_sandbox=True)
    else:
      first_thing["hem_first_thing_created_from"].return_value = "2026-10-20"
      first_thing["created_on_or_after"].return_value = False
    assert await hem(session, tenant).first_thing(ai_client_connected=True) == {"view": "hem"}
    first_thing["get_worklist_counts"].assert_not_called()

  async def test_another_companys_closed_block_does_not_count(self, session: AsyncSession, tenant: Seeded, first_thing: dict[str, Any]) -> None:
    await set_ui_state(session, tenant, {"first_thing_closed": {str(uuid4()): "2026-10-27T08:00:00Z"}})
    assert (await hem(session, tenant).first_thing(ai_client_connected=True))["view"] == "first_thing"

  async def test_open_questions_come_first_even_where_the_block_is_closed(
    self, session: AsyncSession, tenant: Seeded, first_thing: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "COMPANY_QUESTIONS_COMPANY_IDS", str(tenant.company_id))
    first_thing["walk_questions"].return_value = [QUESTION]
    company = str(tenant.company_id)
    await set_ui_state(session, tenant, {"first_thing_closed": {company: "2026-10-27T08:00:00Z"}, "hem_questions_passed": {company: "2026-10-26T08:00:00Z"}})
    assert await hem(session, tenant).first_thing(ai_client_connected=True) == {"view": "questions", "questions": [QUESTION]}
    first_thing["walk_questions"].assert_called_once_with([QUESTION], "2026-10-26T08:00:00Z")

  async def test_questions_are_not_read_where_the_list_is_off(self, session: AsyncSession, tenant: Seeded, first_thing: dict[str, Any]) -> None:
    first_thing["walk_questions"].return_value = [QUESTION]
    assert (await hem(session, tenant).first_thing(ai_client_connected=True))["view"] == "first_thing"
    first_thing["list_app_questions"].assert_not_called()

  async def test_questions_that_cannot_be_read_are_no_questions(
    self, session: AsyncSession, tenant: Seeded, first_thing: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "COMPANY_QUESTIONS_COMPANY_IDS", "*")

    async def broken(session: AsyncSession, company_id: UUID) -> None:
      await session.execute(text("SELECT nothing FROM nowhere"))

    monkeypatch.setattr(agent_inputs, "list_app_questions", broken)
    assert (await hem(session, tenant).first_thing(ai_client_connected=True))["view"] == "first_thing"

  @pytest.mark.parametrize("read", ["active_bank_connections", "transaction_count", "completed_sie_import_count"])
  async def test_a_failed_read_never_sends_a_connected_company_to_the_bank_step(
    self, session: AsyncSession, tenant: Seeded, first_thing: dict[str, Any], monkeypatch: pytest.MonkeyPatch, read: str
  ) -> None:
    monkeypatch.setattr(HemReads, read, AsyncMock(return_value=(None, "timeout")))
    assert await hem(session, tenant).first_thing(ai_client_connected=True) == {"view": "hem"}
    first_thing["pick_first_thing"].assert_not_called()

  @pytest.mark.parametrize(("name", "outcome"), [("pick_first_thing", {"return_value": None}), ("get_worklist_counts", {"side_effect": PortStub("x")})])
  async def test_nothing_to_name_or_counts_nobody_read_is_the_usual_hem(
    self, session: AsyncSession, tenant: Seeded, first_thing: dict[str, Any], name: str, outcome: dict[str, Any]
  ) -> None:
    first_thing[name].configure_mock(**outcome)
    assert await hem(session, tenant).first_thing(ai_client_connected=True) == {"view": "hem"}

  async def test_is_the_usual_hem_until_the_rollout_is_ported(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    assert (await client.get("/hem/first-thing")).json() == {"data": {"view": "hem"}}
