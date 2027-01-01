"""Approving proposals (agent.api.01): ports of src/app/api/pending-operations/[id]/commit/__tests__/{route,refusal,
create-transaction-currency,create-transaction-disabled-payee,grant-approval,set-document-type}.test.ts and
bulk-commit/__tests__/route.test.ts.

What a door makes of the executor's answer is tested with a stand-in; TestExecutor runs the executor itself."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.agent import pending_operations_endpoints as endpoints
from api.agent import repository, service
from api.agent.pending import bulk_commit_budget
from api.agent.pending.commit import transactions
from api.common.structured_errors import get_error_entry
from api.models.user import User
from api.reconciliation import db
from api.settings import settings
from api.tests.agent.conftest import Calls, insert_row, pending_operation, scalars, second_company
from api.tests.fixtures.pg import Seeded, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/pending-operations"
MISSING = "00000000-0000-4000-8000-000000000000"
NOW = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
COMMITTED = {"status": "committed", "data": {"journal_entry_id": "je-1"}, "operation_status": "committed"}


@pytest_asyncio.fixture(autouse=True)
async def _company(tenant: Seeded) -> None: ...


@pytest.fixture
def commit(monkeypatch: pytest.MonkeyPatch) -> Calls:
  """The executor, answering a committed approval unless told otherwise."""
  commit = Calls(COMMITTED)
  monkeypatch.setattr(service, "commit_pending_operation", commit)
  return commit


async def approvals(session: AsyncSession, operation_id: str) -> list[dict[str, Any]]:
  return await db.rows(
    session,
    "SELECT payload, actor FROM processing_history WHERE event_type = 'PendingOperationApproved' AND correlation_id = CAST(:id AS uuid)",
    {"id": operation_id},
  )


class TestCommit:
  @pytest.fixture
  def approve(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, commit: Calls) -> Callable[..., Any]:
    async def approve(operation_type: str, result: dict[str, Any], body: dict[str, Any] | None = None) -> httpx.Response:
      commit.result = result
      operation_id = await pending_operation(session, tenant, None, operation_type=operation_type)
      return await client.post(f"{URL}/{operation_id}/commit", **({"json": body} if body is not None else {}))

    return approve

  async def test_404_for_a_missing_malformed_or_foreign_operation(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, commit: Calls
  ) -> None:
    foreign = await pending_operation(session, tenant, None, company_id=await second_company(session, tenant))
    for operation_id in (MISSING, "op-1", foreign):
      response = await client.post(f"{URL}/{operation_id}/commit")
      assert (response.status_code, response.json()) == (404, {"error": "Pending operation not found"})
    assert commit.seen == []

  @pytest.mark.parametrize(
    "content",
    ["{not json", '{"acknowledged_warnings": "VOUCHER_DUPLICATE_IN_BOOKS"}', '{"expected_duplicate_journal_entry_id": "not-a-uuid"}', "[]"],
  )
  async def test_400_for_a_body_that_is_not_the_approval_body(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, commit: Calls, content: str
  ) -> None:
    operation_id = await pending_operation(session, tenant, None)
    response = await client.post(f"{URL}/{operation_id}/commit", content=content)
    assert (response.status_code, response.json()["error"]["code"]) == (400, "VALIDATION_ERROR")
    assert commit.seen == []

  async def test_answers_the_data_and_records_the_approval(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, user: User, commit: Calls
  ) -> None:
    operation_id = await pending_operation(session, tenant, None, operation_type="create_customer", risk_level="medium")
    response = await client.post(f"{URL}/{operation_id}/commit")
    assert (response.status_code, response.json()) == (200, {"data": {"journal_entry_id": "je-1"}})

    ((_, user_id, company_id, operation), options) = commit.seen[0]
    assert (user_id, company_id, operation["id"]) == (tenant.user_id, tenant.company_id, operation_id)
    # Approves as the app door: a fixable refusal and a possible duplicate keep the proposal, and no warning is confirmed.
    assert options == {
      "commit_method": "user_accept",
      "actor": {"type": "user", "label": user.email},
      "user_email": user.email,
      "keep_fixable_refusals": True,
      "duplicate_review": {},
      "acknowledged_warnings": None,
    }
    (approval,) = await approvals(session, operation_id)
    assert approval == {
      "payload": {
        "operation_id": operation_id,
        "operation_type": "create_customer",
        "risk_level": "medium",
        "outcome": "committed",
        "commit_method": "user_accept",
        "channel": "app",
      },
      "actor": {"type": "user", "id": str(tenant.user_id)},
    }

  async def test_passes_on_both_answers_of_the_person(self, approve: Callable[..., Any], commit: Calls) -> None:
    body = {"acknowledged_warnings": ["VOUCHER_DUPLICATE_IN_BOOKS"], "expected_duplicate_journal_entry_id": MISSING}
    assert (await approve("create_voucher", COMMITTED, body)).status_code == 200
    options = commit.seen[0][1]
    assert options["acknowledged_warnings"] == ["VOUCHER_DUPLICATE_IN_BOOKS"]
    assert options["duplicate_review"] == {"expected_journal_entry_id": MISSING}

  async def test_409_when_the_claim_was_lost(self, approve: Callable[..., Any]) -> None:
    response = await approve("create_customer", {"status": "failed", "error": "Operation is not pending", "http_status": 409})
    assert (response.status_code, response.json()["error"]["code"]) == (409, "PENDING_OPERATION_NOT_PENDING")

  async def test_a_possible_duplicate_answers_its_candidate(self, approve: Callable[..., Any]) -> None:
    candidate = {"journal_entry_id": MISSING, "voucher_label": "A2", "amount": -500}
    response = await approve(
      "categorize_transaction",
      {
        "status": "failed",
        "error": "Möjlig dubblett.",
        "http_status": 409,
        "code": "TRANSACTION_BOOK_POSSIBLE_DUPLICATE",
        "data": {"candidate": candidate},
        "operation_status": "pending",
      },
    )
    error = response.json()["error"]
    assert (response.status_code, error["code"]) == (409, "TRANSACTION_BOOK_POSSIBLE_DUPLICATE")
    assert error["details"] == {"candidate": candidate}

  async def test_missing_accounts_answer_their_numbers(self, approve: Callable[..., Any]) -> None:
    response = await approve(
      "categorize_transaction",
      {
        "status": "failed",
        "error": "Accounts not enabled",
        "http_status": 400,
        "code": "ACCOUNTS_NOT_IN_CHART",
        "account_numbers": ["2645", "2614"],
        "operation_status": "pending",
      },
    )
    error = response.json()["error"]
    assert (response.status_code, error["code"], error["account_numbers"]) == (400, "ACCOUNTS_NOT_IN_CHART", ["2614", "2645"])

  async def test_a_raised_bookkeeping_error_answers_its_envelope_and_any_other_a_500(self, approve: Callable[..., Any], commit: Calls) -> None:
    from api.bookkeeping.service import AccountsNotInChartError

    response = await approve("create_voucher", AccountsNotInChartError(["2645"]))  # type: ignore[arg-type]
    assert (response.status_code, response.json()["error"]["code"]) == (400, "ACCOUNTS_NOT_IN_CHART")
    response = await approve("create_voucher", RuntimeError("connection reset"))  # type: ignore[arg-type]
    assert (response.status_code, response.json()["error"]["code"]) == (500, "INTERNAL_ERROR")

  async def test_carries_the_code_the_details_and_where_the_proposal_landed(self, approve: Callable[..., Any]) -> None:
    response = await approve(
      "create_voucher",
      {
        "status": "rejected",
        "auto_rejected": True,
        "error": "Underlaget är redan bokfört.",
        "http_status": 409,
        "code": "INBOX_ITEM_ALREADY_BOOKED",
        "data": {"journal_entry_id": "je-9"},
        "operation_status": "rejected",
      },
    )
    error = response.json()["error"]
    assert (response.status_code, error["code"], error["message"]) == (409, "INBOX_ITEM_ALREADY_BOOKED", "Underlaget är redan bokfört.")
    assert error["details"] == {"journal_entry_id": "je-9", "operation_status": "rejected"}

  async def test_drops_the_sentence_written_for_an_agent(self, approve: Callable[..., Any]) -> None:
    response = await approve(
      "mark_invoice_paid",
      {
        "status": "rejected",
        "error": "Möjlig dubbelbetalning: en obokförd banktransaktion ser ut att vara betalningen för faktura F-12. "
        + "Matcha banktransaktionen mot fakturan (gnubok_match_transaction_to_invoice) i stället för att bokföra en separat betalning. "
        + "Om det verkligen rör sig om en annan betalning, kör om med allow_duplicate=true.",
        "http_status": 409,
        "operation_status": "rejected",
      },
    )
    assert response.status_code == 409
    assert response.json() == {
      "error": "Möjlig dubbelbetalning: en obokförd banktransaktion ser ut att vara betalningen för faktura F-12. "
      + "Matcha banktransaktionen mot fakturan i stället för att bokföra en separat betalning.",
      "operation_status": "rejected",
    }

  async def test_a_refusal_answers_its_own_english_and_next_step(self, approve: Callable[..., Any]) -> None:
    answer = get_error_entry("DOC_UPLOAD_PERIOD_LOCKED")
    assert answer is not None
    refusal = {"status": "failed", "http_status": 400, "code": "PERIOD_LOCKED", "operation_status": "rejected"}
    data = {"journal_entry_id": "je-9", "message_en": answer.message_en, "remediation": answer.remediation}
    error = (await approve("attach_document_to_transaction", {**refusal, "error": answer.message_sv, "data": data})).json()["error"]
    assert (error["code"], error["message"], error["message_en"]) == ("PERIOD_LOCKED", answer.message_sv, answer.message_en)
    assert error["remediation"] == answer.remediation
    assert (error["details"]["journal_entry_id"], error["details"]["operation_status"]) == ("je-9", "rejected")

    registry = get_error_entry("PERIOD_LOCKED")
    assert registry is not None
    brought_none = {**refusal, "error": "Bokföringen är låst för denna period."}
    error = (await approve("attach_document_to_transaction", brought_none)).json()["error"]
    assert (error["message_en"], error["remediation"]) == (registry.message_en, registry.remediation)

  async def test_a_raw_code_and_raw_english_never_reach_the_person(self, approve: Callable[..., Any]) -> None:
    raw = {"status": "rejected", "error": "ENTRY_NOT_OPEN", "http_status": 409, "code": "VOUCHER_NEEDS_CONFIRMATION", "operation_status": "rejected"}
    error = (await approve("create_voucher", raw)).json()["error"]
    assert error["code"] == "VOUCHER_NEEDS_CONFIRMATION"
    assert "Läs varningarna" in error["message"]

    english = {"status": "rejected", "error": "Credit notes must be issued through the send flow", "http_status": 409, "operation_status": "rejected"}
    response = await approve("send_invoice", english)
    assert (response.status_code, response.json()) == (
      409,
      {"error": "En konflikt uppstod. Ladda om sidan och försök igen.", "operation_status": "rejected"},
    )

  async def test_a_kept_proposal_says_it_still_waits(self, approve: Callable[..., Any]) -> None:
    warnings = [{"code": "VOUCHER_DUPLICATE_IN_BOOKS", "message_sv": "Finns redan.", "message_en": "Exists.", "details": {}}]
    kept = {"status": "failed", "operation_status": "pending"}
    confirm = {**kept, "error": "Verifikationen behöver bekräftas.", "http_status": 409, "code": "VOUCHER_NEEDS_CONFIRMATION", "data": {"warnings": warnings}}
    response = await approve("create_voucher", confirm)
    assert (response.status_code, response.json()["error"]["details"]) == (409, {"warnings": warnings, "operation_status": "pending"})

    session = {**kept, "error": "Sessionen har gått ut. Logga in med BankID igen.", "http_status": 401, "code": "SKATTEVERKET_NOT_CONNECTED"}
    response = await approve("submit_vat_declaration", session)
    assert (response.status_code, response.json()["error"]["details"]) == (401, {"operation_status": "pending"})


class TestExecutor:
  """The approvals that reach the executor itself."""

  async def approve(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, operation_type: str, **values: Any) -> tuple[str, httpx.Response]:
    operation_id = await pending_operation(session, tenant, None, operation_type=operation_type, **values)
    return operation_id, await client.post(f"{URL}/{operation_id}/commit")

  async def status(self, session: AsyncSession, operation_id: str) -> str:
    return (await scalars(session, "SELECT status FROM pending_operations WHERE id = CAST(:id AS uuid)", id=operation_id))[0]

  async def account(self, session: AsyncSession, tenant: Seeded, ledger_account: str, **values: Any) -> str:
    return await insert_row(session, "cash_accounts", company_id=tenant.company_id, ledger_account=ledger_account, name="Bankkonto", **values)

  def row(self, **over: Any) -> dict[str, Any]:
    staged = {"date": "2026-11-20", "amount": -1250, "description": "Hyra november", "currency": "SEK", "ledger_account": "1930"}
    params = {**staged, "bank_connection_id": None, "external_id": None, **over}
    return {"params": params, "preview_data": params, "risk_level": "medium"}

  async def test_an_already_committed_operation_answers_409(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    _, response = await self.approve(client, session, tenant, "create_customer", status="committed", resolved_at=NOW)
    assert (response.status_code, response.json()["error"]["code"]) == (409, "PENDING_OPERATION_NOT_PENDING")

  async def test_books_a_transaction_once(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    tx = await insert_transaction(session, tenant.company_id, tenant.user_id)
    params = {"params": {"transaction_id": str(tx), "category": "expense_office", "vat_treatment": None}}
    operation_id, response = await self.approve(client, session, tenant, "categorize_transaction", **params)
    assert response.status_code == 200
    assert response.json()["data"]["journal_entry_id"]
    assert await self.status(session, operation_id) == "committed"

    again, response = await self.approve(client, session, tenant, "categorize_transaction", **params)
    error = response.json()["error"]
    assert (response.status_code, error["code"]) == (409, "TRANSACTION_ALREADY_CATEGORIZED")
    assert error["message"] == "Transaktionen är redan bokförd. Ångra kategoriseringen om du vill ändra den."
    assert error["details"]["operation_status"] == await self.status(session, again) == "rejected"

  async def test_creates_a_customer(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    params = {"name": "Acme AB", "customer_type": "swedish_business", "email": "info@acme.se"}
    _, response = await self.approve(client, session, tenant, "create_customer", params=params)
    assert response.status_code == 200
    assert await scalars(session, "SELECT name FROM customers WHERE id = CAST(:id AS uuid)", id=response.json()["data"]["customer_id"]) == ["Acme AB"]

  async def test_creates_an_invoice_without_a_number_and_answers_404_for_an_unknown_customer(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
  ) -> None:
    customer = await insert_row(session, "customers", company_id=tenant.company_id, user_id=tenant.user_id, name="Acme AB", customer_type="swedish_business")
    params = {
      "customer_id": customer,
      "items": [{"description": "Konsulttjänster", "quantity": 1, "unit": "st", "unit_price": 15000}],
      "invoice_date": "2026-03-25",
      "due_date": "2026-04-24",
      "currency": "SEK",
    }
    _, response = await self.approve(client, session, tenant, "create_invoice", params=params)
    assert (response.status_code, response.json()["data"]["invoice_number"]) == (200, None)
    _, response = await self.approve(client, session, tenant, "create_invoice", params={**params, "customer_id": MISSING})
    assert (response.status_code, response.json()["error"]) == (404, "Det gick inte att hitta. Det kan ha tagits bort: ladda om sidan.")

  async def test_a_transaction_keeps_to_its_accounts_currency(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(transactions, "fetch_exchange_rate", Calls({"rate": 11.5, "date": "2026-11-20"}))
    account = await self.account(session, tenant, "1948", currency="EUR")
    operation_id, response = await self.approve(client, session, tenant, "create_transaction", **self.row(ledger_account="1948", currency="GBP"))
    error = response.json()["error"]
    assert (response.status_code, error["code"]) == (409, "CASH_ACCOUNT_CURRENCY_MISMATCH")
    assert all(word in error["message"] for word in ("1948", "EUR", "GBP"))
    assert error["details"] == {"ledger_account": "1948", "account_currency": "EUR", "currency": "GBP", "operation_status": "rejected"}
    assert await self.status(session, operation_id) == "rejected"

    _, response = await self.approve(client, session, tenant, "create_transaction", **self.row(ledger_account="1948", currency="EUR", amount=-42.5))
    assert (response.status_code, response.json()["data"]["cash_account_id"]) == (200, account)

  async def test_a_transaction_on_a_turned_off_invoice_payee_waits(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    account = await self.account(session, tenant, "1930", currency="SEK", enabled=False, invoice_payee=True)
    operation_id, response = await self.approve(client, session, tenant, "create_transaction", **self.row())
    error = response.json()["error"]
    assert (response.status_code, error["code"]) == (409, "CASH_ACCOUNT_DISABLED_PAYEE")
    assert error["message"].startswith("Bankkontot på 1930 är avstängt och markerat att visas på fakturor, så transaktionen sparades inte.")
    assert error["details"] == {"ledger_account": "1930", "operation_status": "pending"}
    assert await scalars(session, "SELECT enabled FROM cash_accounts WHERE id = CAST(:id AS uuid)", id=account) == [False]

    # Hidden on invoices it is an ordinary turned-off account, which the same approval turns back on.
    await session.execute(text("UPDATE cash_accounts SET invoice_payee = false WHERE id = CAST(:id AS uuid)"), {"id": account})
    response = await client.post(f"{URL}/{operation_id}/commit")
    assert (response.status_code, response.json()["data"]["cash_account_id"]) == (200, account)
    assert await scalars(session, "SELECT enabled FROM cash_accounts WHERE id = CAST(:id AS uuid)", id=account) == [True]

  async def test_a_transaction_on_an_account_that_is_on_is_stored(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    account = await self.account(session, tenant, "1930", currency="SEK", enabled=True, invoice_payee=True)
    operation_id, response = await self.approve(client, session, tenant, "create_transaction", **self.row())
    assert (response.status_code, response.json()["data"]["cash_account_id"]) == (200, account)
    assert await self.status(session, operation_id) == "committed"

  async def test_a_grant_is_accepted_as_the_person_and_only_while_grants_are_on(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    pattern = {
      "direction": "out",
      "category": "expense_software",
      "vat_treatment": "standard_25",
      "reverse_charge_kind": None,
      "account_number": "5420",
      "line_accounts": ["1930", "2641", "5420"],
    }
    params = {
      "operation_type": "categorize_transaction",
      "counterparty_key": "spotify",
      "counterparty_label": "Spotify AB",
      "pattern": pattern,
      "amount_limit_sek": 200,
      "monthly_limit_sek": None,
      "credential": {"kind": "any"},
      "source": "suggestion",
      "suggestion_key": "create_grant:cp-0123456789abcdef",
    }
    sql = "SELECT id::text, accepted_by, accepted_actor_type FROM company_grants WHERE company_id = :c"
    await session.execute(
      text("""INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
        VALUES (:u, :c, '5420', 'Programvaror', 5, 'expense', 'debit')"""),
      {"u": tenant.user_id, "c": tenant.company_id},
    )
    monkeypatch.setattr(settings, "GRANT_SUGGESTIONS", True)
    _, response = await self.approve(client, session, tenant, "create_grant", params=params, risk_level="high")
    data = response.json()["data"]
    grants = (await session.execute(text(sql), {"c": tenant.company_id})).all()
    assert (response.status_code, data["version"]) == (200, 1)
    assert [tuple(grant) for grant in grants] == [(data["grant_id"], tenant.user_id, "user")]

    monkeypatch.setattr(settings, "GRANT_SUGGESTIONS", False)
    _, response = await self.approve(client, session, tenant, "create_grant", params=params, risk_level="high")
    assert (response.status_code, len((await session.execute(text(sql), {"c": tenant.company_id})).all())) == (409, 1)

  async def document(self, session: AsyncSession, tenant: Seeded, company_id: UUID) -> str:
    return await insert_row(
      session,
      "document_attachments",
      company_id=company_id,
      user_id=tenant.user_id,
      file_name="faktura.pdf",
      storage_path=f"documents/{company_id}/faktura.pdf",
      mime_type="application/pdf",
      sha256_hash="0" * 64,
    )

  async def test_sets_a_document_type(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    document = await self.document(session, tenant, tenant.company_id)
    params = {"params": {"document_id": document, "doc_type": "customer_invoice"}}
    _, response = await self.approve(client, session, tenant, "set_document_type", **params)
    assert (response.status_code, response.json()["data"]["doc_type"]) == (200, "customer_invoice")
    sql = "SELECT decided_by_user_id::text FROM document_classifications WHERE document_id = CAST(:id AS uuid) AND is_current"
    assert await scalars(session, sql, id=document) == [str(tenant.user_id)]

  async def test_refuses_a_document_type_for_a_viewer_a_stranger_and_another_companys_document(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    document = await self.document(session, tenant, await second_company(session, tenant))
    operation_id, response = await self.approve(client, session, tenant, "set_document_type", params={"document_id": document, "doc_type": "receipt"})
    assert (response.status_code, response.json()["error"]["code"]) == (404, "DOC_NOT_FOUND")

    # Even when the door let the approval through: the executor checks the approver itself.
    own = await self.document(session, tenant, tenant.company_id)
    operation_id = await pending_operation(session, tenant, None, operation_type="set_document_type", params={"document_id": own, "doc_type": "receipt"})
    operation = await repository.pending_operation(session, tenant.company_id, operation_id)
    assert operation is not None
    for change in ("UPDATE company_members SET role = 'viewer'", "DELETE FROM company_members"):
      await session.execute(text(f"{change} WHERE company_id = :c AND user_id = :u"), {"c": tenant.company_id, "u": tenant.user_id})
      result = await service.commit_pending_operation(
        session, tenant.user_id, tenant.company_id, operation, commit_method="user_accept", actor={"type": "user"}, keep_fixable_refusals=True
      )
      assert (result["http_status"], result["code"], result["operation_status"]) == (403, "FORBIDDEN", "pending")
    assert await scalars(session, "SELECT count(*) FROM document_classifications WHERE company_id = :c", c=tenant.company_id) == [0]


class TestBulkCommit:
  @pytest.fixture(autouse=True)
  def flushed(self, monkeypatch: pytest.MonkeyPatch, commit: Calls) -> list[int]:
    """How many approvals had run each time the attest mails were sent."""
    flushed: list[int] = []

    async def flush(_self: Any, _session: AsyncSession) -> None:
      flushed.append(len(commit.seen))

    monkeypatch.setattr(endpoints.AttestDecisionBatch, "flush", flush)
    return flushed

  async def bulk(self, client: httpx.AsyncClient, ids: list[str], *groups: str) -> dict[str, Any]:
    response = await client.post(f"{URL}/bulk-commit", json={"ids": ids, **({"acknowledged_groups": list(groups)} if groups else {})})
    assert response.status_code == 200
    return response.json()["data"]

  async def operations(self, session: AsyncSession, tenant: Seeded, count: int, **values: Any) -> list[str]:
    """Staged a second apart, the first the oldest."""
    return [await pending_operation(session, tenant, None, created_at=NOW + timedelta(seconds=n), **values) for n in range(count)]

  def samlingsverifikat(self, *, params: dict[str, Any] | None = None, preview: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
      "operation_type": "bulk_book_transactions",
      "risk_level": "high",
      "params": {"tx_ids": ["tx-1"], "entry_description": "Stripe 2026-06-29", "manual_lines": [], **(params or {})},
      "preview_data": {"mode": "create_new", "tx_sum": 199, "tx_date": "2026-06-29", **(preview or {})},
    }

  def order(self, warnings: list[str]) -> dict[str, Any]:
    entry = {"entry_date": "2026-10-14", "lines": [{"account_number": "1686", "debit_amount": 125, "credit_amount": 0}]}
    return {
      "operation_type": "book_webshop_order",
      "risk_level": "high",
      "params": {"webshop_order_id": "o-1", "lines": []},
      "preview_data": {"row_type": "order", "total_sek": 125, "warnings": warnings, "journal_entry": entry},
    }

  @pytest.mark.parametrize("body", [{"ids": []}, {"ids": ["op-1"]}, {"ids": [MISSING] * 101}, {"ids": [MISSING], "acknowledged_groups": ["create_voucher"]}])
  async def test_400_for_an_invalid_body(self, client: httpx.AsyncClient, commit: Calls, body: dict[str, Any]) -> None:
    assert (await client.post(f"{URL}/bulk-commit", json=body)).status_code == 400
    assert commit.seen == []

  async def test_500_when_the_operations_cannot_be_read(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(session: AsyncSession, *_: Any) -> None:
      await session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(repository, "pending_operations_by_id", failing)
    response = await client.post(f"{URL}/bulk-commit", json={"ids": [MISSING]})
    assert (response.status_code, response.json()) == (500, {"error": "Åtgärderna kunde inte hämtas. Försök igen."})

  async def test_answers_each_and_sums_them(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, commit: Calls) -> None:
    ids = await self.operations(session, tenant, 3)
    handled = await pending_operation(session, tenant, None, status="rejected", resolved_at=NOW, created_at=NOW + timedelta(hours=1))
    high = await pending_operation(session, tenant, None, risk_level="high", created_at=NOW + timedelta(hours=2))
    foreign = await pending_operation(session, tenant, None, company_id=await second_company(session, tenant))
    answers = {
      ids[0]: COMMITTED,
      ids[1]: {"status": "failed", "error": "boom", "http_status": 500},
      ids[2]: {"status": "rejected", "auto_rejected": True, "error": "gone", "http_status": 404},
    }
    commit.result = lambda _session, _user, _company, operation, **_: answers[operation["id"]]

    data = await self.bulk(client, [*ids, handled, high, foreign])

    assert data["results"] == [
      {"id": ids[0], "status": "committed"},
      {
        "id": ids[1],
        "status": "failed",
        "error": "Ett oväntat fel uppstod. Försök igen om en stund, och kontakta support om det fortsätter.",
      },
      {"id": ids[2], "status": "rejected", "error": "Det gick inte att hitta. Det kan ha tagits bort: ladda om sidan."},
      {"id": handled, "status": "skipped", "error": "Redan hanterad (avvisad)"},
      {"id": high, "status": "skipped", "error": "Hög risk: kräver individuellt godkännande"},
      {"id": foreign, "status": "failed", "error": "Åtgärden kunde inte hittas."},
    ]
    assert data["summary"] == {"total": 6, "committed": 1, "failed": 2, "skipped": 2, "rejected": 1, "not_started": 0}
    assert len(commit.seen) == 3
    assert [(await approvals(session, id_))[0]["payload"]["outcome"] for id_ in ids] == ["committed", "failed", "rejected"]

  async def test_a_refusal_keeps_its_own_swedish_sentence(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, commit: Calls) -> None:
    answer = get_error_entry("DOC_UPLOAD_PERIOD_LOCKED")
    assert answer is not None
    commit.result = {"status": "failed", "error": answer.message_sv, "http_status": 400, "code": "PERIOD_LOCKED", "operation_status": "rejected"}
    (id_,) = await self.operations(session, tenant, 1)
    assert (await self.bulk(client, [id_]))["results"] == [{"id": id_, "status": "failed", "error": answer.message_sv}]

  async def test_commits_oldest_staged_first(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, commit: Calls) -> None:
    first, second, third = await self.operations(session, tenant, 3)
    data = await self.bulk(client, [third, second, first, MISSING])
    assert [args[3]["id"] for args, _ in commit.seen] == [first, second, third]
    # An id without a row is still reported, after the ones that ran.
    assert [result["id"] for result in data["results"]] == [first, second, third, MISSING]

  async def test_one_batch_of_attest_answers_sent_once_after_the_loop(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, user: User, commit: Calls, flushed: list[int]
  ) -> None:
    await self.bulk(client, await self.operations(session, tenant, 3, operation_type="approve_supplier_invoice"))
    batches = [options.pop("attest_decisions") for _, options in commit.seen]
    assert len({id(batch) for batch in batches}) == 1
    actor = {"type": "user", "label": user.email}
    assert all(options == {"commit_method": "bulk_accept", "actor": actor, "user_email": user.email} for _, options in commit.seen)
    assert flushed == [3]

  async def test_an_approval_that_raises_keeps_the_ones_before_it(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, commit: Calls, flushed: list[int]
  ) -> None:
    ids = await self.operations(session, tenant, 2)

    async def run(other: AsyncSession, _user: Any, _company: Any, operation: dict[str, Any], **_: Any) -> dict[str, Any]:
      await other.execute(text("UPDATE pending_operations SET status = 'committing' WHERE id = CAST(:id AS uuid)"), {"id": operation["id"]})
      if operation["id"] == ids[1]:
        await other.execute(text("SELECT 1 / 0"))
      return COMMITTED

    commit.result = run
    response = await client.post(f"{URL}/bulk-commit", json={"ids": ids})
    assert response.status_code == 500
    assert flushed == [2]
    sql = "SELECT status FROM pending_operations WHERE id = CAST(:id AS uuid)"
    assert [(await scalars(session, sql, id=id_))[0] for id_ in ids] == ["committing", "pending"]

  async def test_an_acknowledged_group_is_committed_and_recorded(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, commit: Calls) -> None:
    (id_,) = await self.operations(session, tenant, 1, **self.samlingsverifikat())
    for groups in ([], ["webshop_order_book"]):
      assert [result["status"] for result in (await self.bulk(client, [id_], *groups))["results"]] == ["skipped"]
    assert commit.seen == []
    assert (await self.bulk(client, [id_], "bulk_book_create_new"))["results"] == [{"id": id_, "status": "committed"}]
    assert (await approvals(session, id_))[0]["payload"]["shared_acknowledgment"] == "bulk_book_create_new"

  async def test_individual_risk_stays_individual(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, commit: Calls) -> None:
    ids = [
      await pending_operation(session, tenant, None, **values)
      for values in (
        self.samlingsverifikat(params={"existing_journal_entry_id": "je-1"}),
        self.samlingsverifikat(params={"force": True}),
        self.samlingsverifikat(preview={"compliance_warning": "Underlag saknas"}),
        {"operation_type": "create_voucher", "risk_level": "high"},
      )
    ]
    data = await self.bulk(client, ids, "bulk_book_create_new")
    assert data["summary"]["skipped"] == 4
    assert commit.seen == []

  async def test_acknowledged_webshop_orders_except_one_with_a_warning(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    clean = await pending_operation(session, tenant, None, created_at=NOW, **self.order([]))
    warned = await pending_operation(session, tenant, None, **self.order(["foreign_vat"]))
    data = await self.bulk(client, [clean, warned], "webshop_order_book")
    assert {result["id"]: result["status"] for result in data["results"]} == {clean: "committed", warned: "skipped"}
    assert (await approvals(session, clean))[0]["payload"]["shared_acknowledgment"] == "webshop_order_book"

  async def test_stops_claiming_once_the_budget_is_spent(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    tenant: Seeded,
    commit: Calls,
    flushed: list[int],
    monkeypatch: pytest.MonkeyPatch,
  ) -> None:
    # Each approval takes 100 s: the second ends past the 180 s budget.
    monkeypatch.setattr(bulk_commit_budget, "now_ms", lambda: len(commit.seen) * 100_000)
    ids = await self.operations(session, tenant, 3)
    done = await pending_operation(session, tenant, None, status="committed", resolved_at=NOW, created_at=NOW + timedelta(hours=1))
    data = await self.bulk(client, [*ids, done])
    assert data["results"] == [
      {"id": ids[0], "status": "committed"},
      {"id": ids[1], "status": "committed"},
      {"id": ids[2], "status": "not_started"},
      # An already handled one still gets its answer past the budget: nothing is claimed for it.
      {"id": done, "status": "skipped", "error": "Redan hanterad (godkänd)"},
    ]
    assert data["summary"]["not_started"] == 1
    assert (len(commit.seen), await approvals(session, ids[2]), flushed) == (2, [], [2])
