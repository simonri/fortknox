"""The Att göra rows that name what is due, over real rows. Ports of src/lib/worklist/__tests__/{attest-due, attested-to-pay,
documents-to-sign, payments-to-sign, payments-verification-due, supplier-payee-change}.test.ts and the lists of categories.test.ts."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.agent import service
from api.agent.worklist import due
from api.agent.worklist.overdue_summary import summarize_overdue_invoices
from api.agent.worklist.types import PaymentFailedDue, SupplierPayeeChangeDue
from api.tests.agent.worklist_world import OTHER, LogLines, Work
from api.tests.banking.ingest_world import statements
from api.tests.invoicing.collections_world import insert_connection
from api.transactions.payments.order_status import UNANSWERED_SIGNING_MINUTES
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

type Row = dict[str, Any]


async def read(work: Work, name: str, *args: Any, **options: Any) -> Any:
  return await getattr(due, name)(work.session, work.company_id, *args, **options)


def ids(rows: list[Row], key: str = "supplier_invoice_id") -> list[str]:
  return [row[key] for row in rows]


@pytest.mark.parametrize(
  ("name", "needle", "category", "empty"),
  [
    ("get_overdue_invoices_due", "FROM invoices", "overdue_invoice", None),
    ("list_attested_to_pay_due", "FROM supplier_invoices", "attested_to_pay", None),
    ("list_supplier_payee_changes_due", "FROM supplier_invoices", "supplier_payee_change", []),
    ("list_payments_failed_due", "FROM payment_orders", "payment_failed", []),
    ("list_payments_to_sign_due", "FROM payment_orders", "payments_to_sign", None),
    ("list_expense_payouts_due", "FROM expense_claims", "expense_payout", []),
    ("list_skattekonto_payment_due", "FROM skattekonto_transactions", "skattekonto_payment_due", None),
  ],
)
async def test_a_list_that_cannot_be_read_is_empty_and_logged(
  work: Work, worklist_log: LogLines, name: str, needle: str, category: str, empty: list[Row] | None
) -> None:
  assert await read(work, name) == empty
  assert worklist_log.errors == []
  async with work.unreadable(needle):
    assert await read(work, name) == empty
  assert [message for message, _ in worklist_log.errors] == [f"worklist count failed: {category}"]


class TestBankSwitch:
  NOW = datetime(2026, 10, 20, 8, tzinfo=UTC)
  STATE: Row = {"state": "pending", "uncovered": [{"connection_id": "c3", "bank_name": "Wise"}], "open_payments": 0}

  def campaign(self, monkeypatch: pytest.MonkeyPatch, answer: Callable[[], Any]) -> list[Any]:
    asked: list[Any] = []

    async def state(_session: Any, company_id: UUID, *, now: datetime) -> Any:
      asked.append((company_id, now))
      return answer()

    monkeypatch.setattr(due, "switch_state_for", state)
    return asked

  async def test_is_empty_while_the_campaign_does_not_apply_or_cannot_be_read(
    self, work: Work, monkeypatch: pytest.MonkeyPatch, worklist_log: LogLines
  ) -> None:
    asked = self.campaign(monkeypatch, lambda: None)
    assert await read(work, "list_bank_switch_due", self.NOW) == []
    assert asked == [(work.company_id, self.NOW)]
    self.campaign(monkeypatch, lambda: 1 / 0)
    assert await read(work, "list_bank_switch_due", self.NOW) == []
    assert [message for message, _ in worklist_log.errors] == ["worklist count failed: bank_switch"]

  async def test_is_a_row_per_connection_still_to_switch_past_the_deadline_too(self, work: Work, monkeypatch: pytest.MonkeyPatch) -> None:
    for deadline in (
      {"deadline": "2026-11-09", "days_left": 20, "passed": False, "urgent": False},
      {"deadline": "2026-11-09", "days_left": -3, "passed": True, "urgent": True},
    ):
      pending = [{"connection_id": "c1", "bank_name": "Swedbank"}, {"connection_id": "c2", "bank_name": "SEB"}]
      self.campaign(monkeypatch, lambda deadline=deadline, pending=pending: {**self.STATE, "pending": pending, **deadline})  # type: ignore[misc]
      assert await read(work, "list_bank_switch_due", self.NOW) == [{**connection, **deadline} for connection in pending]


class TestOverdueInvoices:
  TODAY = "2026-10-13"

  @pytest_asyncio.fixture(autouse=True)
  async def connected(self, work: Work) -> None:
    self.connection = await insert_connection(work.session, work.company_id, work.user_id)

  async def overdue(self, work: Work) -> Any:
    return await read(work, "get_overdue_invoices_due", self.TODAY)

  async def case(self, work: Work, invoice_id: str, **columns: Any) -> None:
    row = {"connection_id": self.connection, "origin": "handover", "start_step": "reminder", "claim_amount": 100, "bank_check": {}}
    sent = {"submission_status": "registered", "provider_case_ref": str(uuid4())}
    await work.insert("collection_cases", invoice_id=invoice_id, **{**row, **sent, **columns})

  async def test_every_overdue_invoice_is_one_group_by_due_date_and_open_remainder(self, work: Work) -> None:
    customer = await work.customer()
    await work.owed(customer, "1", 1000, due_date="2026-08-31")
    await work.owed(customer, "2", 2000, due_date="2026-09-15", status="partially_paid", remaining_amount="500.25")
    await work.owed(customer, "3", "99.5", due_date="2026-10-12", status="overdue")
    # Due today, settled, a draft, a credit note, a quote, another company's.
    await work.owed(customer, "4", 100, due_date=self.TODAY)
    await work.owed(customer, "5", 100, due_date="2026-09-01", status="overdue", remaining_amount=0)
    await work.owed(customer, "6", 100, due_date="2026-09-01", status="draft")
    await work.owed(customer, "7", 100, due_date="2026-09-01", credited_invoice_id=str(uuid4()))
    await work.owed(customer, "8", 100, due_date="2026-09-01", document_type="proforma")
    await work.owed(customer, "9", 100, due_date="2026-09-01", company_id=OTHER)
    assert await self.overdue(work) == {
      "count": 3,
      "remaining_sek": Decimal("1599.75"),
      "unconverted_count": 0,
      "oldest_due_date": "2026-08-31",
      "oldest_days_overdue": 43,
    }

  async def test_leaves_out_what_hos_inkasso_lists(self, work: Work, worklist_log: LogLines) -> None:
    customer = await work.customer()
    with_provider, delivered, refused, _plain = [await work.owed(customer, str(n), 1250, due_date="2026-09-30") for n in range(4)]
    await self.case(work, with_provider, stage="reminder")
    # The provider only delivered the invoice: still the user's to follow up.
    await self.case(work, delivered, stage="invoice_sent", start_step="invoice", origin="distribution")
    await self.case(work, refused, stage="closed_other", is_open=False, submission_status="failed", closed_at="2026-10-01T00:00:00+00:00")
    found = await self.overdue(work)
    assert (found["count"], found["remaining_sek"]) == (2, 2500)
    # A failed read leaves nothing out: shown twice rather than hidden.
    async with work.unreadable("collection_cases"):
      assert (await self.overdue(work))["count"] == 4
    assert [message for message, _ in worklist_log.warnings] == [
      "worklist overdue_invoice: open collection cases unavailable",
      "worklist overdue_invoice: collection attention unavailable",
    ]
    assert worklist_log.errors == []

  async def test_is_none_when_every_overdue_invoice_is_at_the_provider(self, work: Work) -> None:
    invoice = await work.owed(await work.customer(), "1", 1250, due_date="2026-09-30")
    assert (await self.overdue(work))["count"] == 1
    await self.case(work, invoice, stage="reminder")
    assert await self.overdue(work) is None

  def row(self, **overrides: Any) -> Row:
    return {"due_date": "2026-10-01", "total": Decimal(100), "total_sek": Decimal(100), "remaining_amount": Decimal(100), "currency": "SEK", **overrides}

  async def test_a_foreign_invoice_counts_its_share_of_its_sek_amount_or_is_counted_apart(self) -> None:
    euro = self.row(currency="EUR", total=Decimal(200), total_sek=Decimal(2300), remaining_amount=Decimal(50))
    summed = summarize_overdue_invoices([euro, self.row(remaining_amount=Decimal("10.1"))], self.TODAY)
    assert summed is not None
    assert (summed["count"], summed["remaining_sek"], summed["unconverted_count"]) == (2, Decimal("585.1"), 0)
    unconverted = summarize_overdue_invoices([self.row(currency="USD", total_sek=None, remaining_amount=Decimal(70)), self.row()], self.TODAY)
    assert unconverted is not None
    assert (unconverted["count"], unconverted["remaining_sek"], unconverted["unconverted_count"]) == (2, 100, 1)
    assert summarize_overdue_invoices([], self.TODAY) is None


class TestAttestsDue:
  """Anna and Bo attest together from 1 000 kr; Cilla registered the invoices, but for Anna's own."""

  async def seed(self, work: Work, *, role: str = "member", method: str = "accrual", **policy: Any) -> None:
    self.anna, self.bo, self.cilla = await work.member(role), await work.member(), await work.member()
    await work.settings(accounting_method=method)
    row = {"enabled": True, "threshold_amount": 1000, "mode": "all", "attesters": [str(self.anna), str(self.bo)], "preparer_may_attest": False}
    await work.insert("company_attest_policies", **{**row, **policy})
    supplier = await work.supplier("Kontorsvaror AB")
    self.due = await work.supplier_invoice(supplier, user_id=str(self.cilla))
    await work.supplier_invoice(supplier, user_id=str(self.cilla), total=10)
    self.mine = await work.supplier_invoice(supplier, user_id=str(self.anna), due_date="2026-11-03")
    self.given = await work.supplier_invoice(supplier, user_id=str(self.cilla), due_date="2026-11-02")
    await work.supplier_invoice(supplier, user_id=str(self.cilla), approved_at="2026-10-02T09:00:00Z", status="overdue")
    await self.decide(work, self.given, self.anna, "approved", "2026-10-01T09:00:00Z")

  async def decide(self, work: Work, invoice_id: str, user_id: UUID, decision: str, at: str) -> None:
    await work.insert("supplier_invoice_attestations", supplier_invoice_id=invoice_id, user_id=str(user_id), decision=decision, decided_at=at)

  async def attests(self, work: Work, user_id: UUID) -> list[str]:
    return ids(await read(work, "list_supplier_invoice_attests_due", user_id))

  async def test_the_invoices_waiting_for_this_attester(self, work: Work) -> None:
    await self.seed(work)
    # Above the threshold, not her own, and not already approved by her.
    assert await read(work, "list_supplier_invoice_attests_due", self.anna) == [
      {
        "supplier_invoice_id": self.due,
        "supplier_name": "Kontorsvaror AB",
        "supplier_invoice_number": "F-1",
        "arrival_number": 1,
        "total": 5000,
        "currency": "SEK",
        "due_date": "2026-10-31",
      }
    ]
    assert await self.attests(work, self.cilla) == []
    # A rejection restarts the round.
    await self.decide(work, self.given, self.bo, "rejected", "2026-10-02T09:00:00Z")
    assert await self.attests(work, self.anna) == [self.due, self.given]

  @pytest.mark.parametrize(
    ("seed", "listed"),
    [({"role": "invoicer"}, 0), ({"method": "cash"}, 0), ({"enabled": False}, 0), ({"role": "viewer"}, 1), ({"role": "member"}, 1)],
  )
  async def test_who_has_rows(self, work: Work, seed: Row, listed: int) -> None:
    await self.seed(work, **seed)
    assert len(await self.attests(work, self.anna)) == listed

  async def test_is_empty_without_a_policy(self, work: Work) -> None:
    await work.supplier_invoice()
    assert await self.attests(work, work.user_id) == []

  async def test_an_invoice_above_my_limit_is_the_row_of_someone_whose_limit_covers_it(self, work: Work) -> None:
    await self.seed(work, mode="any")
    await work.insert("company_attest_limits", user_id=str(self.anna), max_amount_sek=1000)
    assert await self.attests(work, self.anna) == []
    assert await self.attests(work, self.bo) == [self.due, self.given, self.mine]
    # With two attesters from 1 000 kr hers counts as one of the two; once given, the invoice waits for Bo.
    await work.session.execute(text("UPDATE company_attest_policies SET two_step_from_sek = 1000"))
    assert await self.attests(work, self.anna) == [self.due]
    assert await self.attests(work, self.bo) == [self.due, self.given, self.mine]

  @pytest.mark.parametrize("table", ["supplier_invoices", "company_attest_policies", "company_members"])
  async def test_a_failed_read_lists_nothing(self, work: Work, worklist_log: LogLines, table: str) -> None:
    await self.seed(work)
    async with work.unreadable(f"FROM {table}"):
      assert await self.attests(work, self.anna) == []
    [(message, fields)] = worklist_log.errors
    assert message == "worklist count failed: supplier_invoice_attest_due"
    assert fields == {"companyId": str(work.company_id), "reason": "boom", "code": "P0001"}


class TestAttestedToPay:
  TODAY = "2026-10-31"

  async def seed(self, work: Work, *, method: str = "accrual", policy: bool = True) -> None:
    await work.settings(accounting_method=method)
    if policy:
      await work.insert("company_attest_policies", enabled=True, mode="any", attesters=[str(uuid4())])

  async def invoice(self, work: Work, *, attested: bool = True, **columns: Any) -> str:
    state = {"status": "approved", "approved_at": "2026-10-31T10:00:00Z"} if attested else {}
    return await work.supplier_invoice(total=11250, **{"due_date": "2026-11-19", **state, **columns})

  async def to_pay(self, work: Work, **options: Any) -> Any:
    return await read(work, "list_attested_to_pay_due", today=self.TODAY, **options)

  async def test_an_invoice_whose_bank_payment_failed_is_the_payment_failed_rows(self, work: Work) -> None:
    await self.seed(work)
    refused = await self.invoice(work)
    await work.payment_order("rejected", supplier_invoice_id=refused, created_at="2026-10-30T10:00:00Z")
    [row] = await read(work, "list_payments_failed_due")
    assert (row["supplier_invoice_id"], row["status"]) == (refused, "rejected")
    assert set(row) == PaymentFailedDue.__required_keys__
    assert await self.to_pay(work) is None
    assert await self.to_pay(work, payments_failed=[{"supplier_invoice_id": refused}]) is None
    # One that row does not show (past its scan) stays here, so none falls between the two.
    assert await self.to_pay(work, payments_failed=[]) == {"count": 1, "next_due": "2026-11-19", "overdue": 0}

  async def test_a_newer_payment_makes_the_failed_one_history_and_a_part_paid_invoice_counts(self, work: Work) -> None:
    await self.seed(work)
    retried = await self.invoice(work)
    await self.invoice(work, status="partially_paid", remaining_amount=6000, due_date="2026-11-25")
    await work.payment_order("rejected", supplier_invoice_id=retried, created_at="2026-10-20T10:00:00Z")
    await work.payment_order("cancelled", supplier_invoice_id=retried, created_at="2026-10-30T10:00:00Z")
    assert await self.to_pay(work) == {"count": 2, "next_due": "2026-11-19", "overdue": 0}

  @pytest.mark.parametrize(("method", "policy"), [("cash", False), ("accrual", False), ("cash", True)])
  async def test_without_an_attest_step_every_unpaid_invoice_counts(self, work: Work, method: str, policy: bool) -> None:
    await self.seed(work, method=method, policy=policy)
    await self.invoice(work)
    await self.invoice(work, attested=False)
    await self.invoice(work, attested=False, status="overdue", due_date="2026-10-01")
    await self.invoice(work, attested=False, status="partially_paid", remaining_amount=500, due_date="2026-11-25")
    await self.invoice(work, company_id=OTHER)
    assert await self.to_pay(work) == {"count": 4, "next_due": "2026-10-01", "overdue": 1}

  async def test_leaves_out_what_is_not_the_payers_to_do(self, work: Work) -> None:
    await self.seed(work, method="cash", policy=False)
    await self.invoice(work, attested=False, remaining_amount="0.004")
    await self.invoice(work, attested=False, auto_debit=True)
    at_bank = await self.invoice(work, attested=False)
    await work.payment_order("awaiting_signature", supplier_invoice_id=at_bank)
    refused = await self.invoice(work, attested=False)
    await self.invoice(work, attested=False, due_date="2026-11-30")
    assert await self.to_pay(work, payments_failed=[{"supplier_invoice_id": refused}]) == {"count": 1, "next_due": "2026-11-30", "overdue": 0}

  async def test_reads_no_payments_when_nothing_is_left_to_pay(self, work: Work) -> None:
    await self.seed(work, method="cash", policy=False)
    await self.invoice(work, attested=False, status="paid", remaining_amount=0)
    async with statements(work.session) as seen:
      assert await self.to_pay(work) is None
    assert seen
    assert not [sql for sql in seen if "payment_orders" in sql]


class TestPayeeChanges:
  async def test_an_undecided_account_is_a_row_until_decided_or_on_the_card(self, work: Work) -> None:
    supplier = await work.supplier("Derome Bygg AB", bankgiro="5050-1055")
    invoice = await work.supplier_invoice(supplier, payee_bankgiro="9020-0007")
    [row] = await read(work, "list_supplier_payee_changes_due")
    assert {key: row[key] for key in ("supplier_invoice_id", "supplier_name", "supplier_invoice_number", "alert", "decision", "hold")} == {
      "supplier_invoice_id": invoice,
      "supplier_name": "Derome Bygg AB",
      "supplier_invoice_number": "F-1",
      "alert": "changed",
      "decision": None,
      "hold": "payee_unconfirmed",
    }
    assert (row["old_payee"], row["new_payee"]) == ("BG 5050-1055", "BG 9020-0007")
    assert set(row) == SupplierPayeeChangeDue.__required_keys__

    for decision in ("confirmed", "rejected"):
      await work.session.execute(text("DELETE FROM supplier_payee_confirmations"))
      await work.insert("supplier_payee_confirmations", supplier_id=supplier, payee_key="bankgiro:90200007", decision=decision, decided_by=str(work.user_id))
      assert await read(work, "list_supplier_payee_changes_due") == []
    await work.session.execute(text("DELETE FROM supplier_payee_confirmations"))
    assert len(await read(work, "list_supplier_payee_changes_due")) == 1
    await work.session.execute(text("UPDATE suppliers SET bankgiro = '9020-0007' WHERE id = :s"), {"s": supplier})
    assert await read(work, "list_supplier_payee_changes_due") == []


class TestPaymentsToSign:
  async def test_the_waiting_payments_are_one_row(self, work: Work) -> None:
    await work.payment_order("executed")
    assert await read(work, "list_payments_to_sign_due") is None
    await work.payment_order("approved", amount=800, requested_execution_date="2026-11-24")
    assert await read(work, "list_payments_to_sign_due") == {"count": 1, "to_approve": 0, "next_date": "2026-11-24", "amount": 800, "currency": "SEK"}
    await work.payment_order("draft", amount=12500, requested_execution_date="2026-11-27")
    await work.payment_order("draft", amount="3999.5", requested_execution_date="2026-11-20")
    assert await read(work, "list_payments_to_sign_due") == {
      "count": 3,
      "to_approve": 2,
      "next_date": "2026-11-20",
      "amount": Decimal("17299.5"),
      "currency": "SEK",
    }


class TestDocumentsToSign:
  NOW = datetime(2026, 10, 25, 10, tzinfo=UTC)

  @pytest.fixture(autouse=True)
  def switched_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(due, "signing_switched_on", lambda _company: True)

  async def request(self, work: Work, title: str, expires_at: str, **columns: Any) -> str:
    row = {"created_by": str(work.user_id), "created_via": "app", "document_id": str(uuid4()), "document_sha256": "0" * 64}
    return await work.insert("signing_requests", title=title, expires_at=expires_at, created_at="2026-10-01T10:00:00Z", **{**row, "status": "open", **columns})

  async def signer(self, work: Work, request_id: str, **columns: Any) -> str:
    row = {"position": 1, "name": "Anna Andersson", "token_hash": uuid4().hex * 2, "status": "pending"}
    return await work.insert("signing_request_signers", signing_request_id=request_id, **{**row, **columns})

  async def to_sign(self, work: Work) -> Any:
    return await read(work, "list_documents_to_sign", work.user_id, self.NOW)

  async def test_the_persons_open_requests_soonest_expiry_first(self, work: Work) -> None:
    contract, minutes = (
      await self.request(work, "Hyresavtal", "2026-11-08T10:00:00Z"),
      await self.request(work, "Styrelseprotokoll", "2026-10-30T10:00:00Z"),
    )
    first, second = await self.signer(work, contract), await self.signer(work, minutes, role_label="Styrelseledamot")
    await self.signer(work, contract, user_id=str(uuid4()), position=2)
    await self.signer(work, contract, status="declined", declined_at="2026-10-20T10:00:00Z", position=3)
    await self.signer(work, await self.request(work, "Avbrutet", "2026-11-08T10:00:00Z", status="cancelled", cancelled_at="2026-10-20T10:00:00Z"))
    await self.signer(work, await self.request(work, "Utgånget", "2026-10-25T09:59:59Z"))
    await self.signer(work, await self.request(work, "Annat bolag", "2026-11-08T10:00:00Z", company_id=OTHER), company_id=OTHER)
    assert await self.to_sign(work) == [
      {
        "signer_id": second,
        "signing_request_id": minutes,
        "title": "Styrelseprotokoll",
        "role_label": "Styrelseledamot",
        "expires_at": "2026-10-30T10:00:00+00:00",
      },
      {"signer_id": first, "signing_request_id": contract, "title": "Hyresavtal", "role_label": None, "expires_at": "2026-11-08T10:00:00+00:00"},
    ]

  async def test_never_reads_the_token_or_the_bankid_session(self, work: Work) -> None:
    async with statements(work.session) as seen:
      assert await self.to_sign(work) == []
    [sql] = [sql for sql in seen if "signing_request_signers" in sql]
    assert not any(column in sql for column in ("token_hash", "bankid_session_id", "poll_lease"))

  async def test_is_empty_and_reads_nothing_while_signing_is_switched_off(self, work: Work, monkeypatch: pytest.MonkeyPatch) -> None:
    await self.signer(work, await self.request(work, "Hyresavtal", "2026-11-08T10:00:00Z"))
    monkeypatch.setattr(due, "signing_switched_on", lambda _company: False)
    async with statements(work.session) as seen:
      assert await self.to_sign(work) == []
    assert seen == []

  async def test_a_failed_read_lists_nothing(self, work: Work, worklist_log: LogLines) -> None:
    await self.signer(work, await self.request(work, "Hyresavtal", "2026-11-08T10:00:00Z"))
    async with work.unreadable("signing_request_signers"):
      assert await self.to_sign(work) == []
    assert [message for message, _ in worklist_log.errors] == ["worklist count failed: documents_to_sign"]


class TestPaymentsVerification:
  NOW = datetime(2026, 10, 13, 10, tzinfo=UTC)
  NOT_STARTED: Row = {"state": "not_started", "valid_until": None, "days_left": None}

  @pytest.fixture(autouse=True)
  def admitted(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    door: dict[str, Any] = {"ok": True}

    async def admits(*_: Any) -> dict[str, Any]:
      return door

    monkeypatch.setattr(due, "payments_admitted", admits)
    return door

  async def record(self, work: Work, **columns: Any) -> None:
    await work.session.execute(text("DELETE FROM company_payment_verifications"))
    row = {"status": "valid", "valid_until": "2027-10-03", "checked_at": "2026-10-13T09:00:00Z"}
    await work.insert("company_payment_verifications", **{**row, **columns})

  async def never_started(self, work: Work, *, psu_type: str = "business") -> None:
    """The provider answered not verified and nobody made a form; the company pays from one account."""
    await self.record(work, status="invalid", valid_until=None)
    connection = await work.insert("bank_connections", bank_name="Swedbank", psu_type=psu_type, status="active", aggregator="enable_banking")
    row = {"name": "Företagskonto", "ledger_account": "1930", "currency": "SEK", "enabled": True, "source": "enable_banking"}
    await work.insert("cash_accounts", iban="SE3550000000054910000003", bank_connection_id=connection, **row)

  async def file(self, work: Work, created_at: str) -> None:
    row = {"format": "pain001", "total_amount": 100, "item_count": 1, "msg_id": str(uuid4()), "debtor_snapshot": {}}
    await work.insert("supplier_payment_batches", created_at=created_at, **row)

  async def verification(self, work: Work) -> Any:
    return await read(work, "list_payments_verification_due", self.NOW)

  async def test_is_due_from_thirty_days_before_it_ends(self, work: Work) -> None:
    assert await self.verification(work) is None
    for columns, expected in (
      ({}, None),
      ({"valid_until": "2026-11-01"}, {"state": "expiring", "valid_until": "2026-11-01", "days_left": 19}),
      ({"valid_until": "2026-10-01"}, {"state": "expired", "valid_until": "2026-10-01", "days_left": -12}),
      ({"status": "invalid", "valid_until": "2026-09-01"}, {"state": "expired", "valid_until": "2026-09-01", "days_left": -42}),
      # A renewal form is open.
      (
        {"status": "invalid", "valid_until": "2026-10-01", "link_created_at": "2026-10-13T09:00:00Z", "link_expires_at": "2026-10-14T09:00:00Z"},
        None,
      ),
    ):
      await self.record(work, **columns)
      assert await self.verification(work) == expected, columns

  async def test_is_none_outside_the_pilot_and_on_a_failed_read(self, work: Work, admitted: dict[str, Any], worklist_log: LogLines) -> None:
    await self.record(work, valid_until="2026-10-20")
    async with work.unreadable("company_payment_verifications"):
      assert await self.verification(work) is None
    assert [message for message, _ in worklist_log.errors] == ["worklist count failed: payments_verification_renewal"]
    admitted["ok"] = False
    async with statements(work.session) as seen:
      assert await self.verification(work) is None
    assert not [sql for sql in seen if "company_payment_verifications" in sql]

  async def test_the_first_one_is_due_once_the_company_pays_here(self, work: Work, worklist_log: LogLines) -> None:
    await self.never_started(work)
    assert await self.verification(work) is None
    await self.file(work, "2026-08-14T09:59:59Z")
    assert await self.verification(work) is None
    await self.file(work, "2026-08-14T10:00:00Z")
    assert await self.verification(work) == self.NOT_STARTED
    async with work.unreadable("supplier_payment_batches"):
      assert await self.verification(work) is None
    assert [message for message, _ in worklist_log.errors] == ["worklist count failed: payments_verification_renewal"]
    # Never asked the provider: the payments page does that first.
    await self.record(work, status="invalid", valid_until=None, checked_at=None)
    assert await self.verification(work) is None
    # A form was made, started and not finished.
    await self.record(work, status="invalid", valid_until=None, link_created_at="2026-10-11T09:00:00Z", link_expires_at="2026-10-12T09:00:00Z")
    assert await self.verification(work) is None

  async def test_a_bank_payment_counts_as_a_payment_file_does(self, work: Work) -> None:
    await self.never_started(work)
    await work.payment_order("cancelled", created_at="2026-10-01T10:00:00Z")
    assert await self.verification(work) == self.NOT_STARTED

  async def test_a_private_account_pays_without_the_verification(self, work: Work) -> None:
    await self.never_started(work, psu_type="personal")
    await self.file(work, "2026-10-01T10:00:00Z")
    assert await self.verification(work) is None


class TestExpensePayouts:
  async def test_one_row_per_person_oldest_debt_first(self, work: Work) -> None:
    anna = str(uuid4())
    c1 = await work.claim("Jakob", "1240.00", "2026-09-03")
    c2, c3 = await work.claim("Anna Berg", 1196, "2026-09-02", anna), await work.claim("Anna Berg", 400, "2026-09-06", anna)
    c4 = await work.claim("Jakob", "0.1", "2026-09-07")
    await work.claim("Anna Berg", 99, "2026-09-01", anna, status="paid", payout_batch_id=str(uuid4()))
    people = await read(work, "list_expense_payouts_due")
    assert [{**person, "claim_ids": set(person["claim_ids"])} for person in people] == [
      {
        "key": anna,
        "employee_id": anna,
        "claimant_name": "Anna Berg",
        "liability_account": "2820",
        "claim_count": 2,
        "claim_ids": {c2, c3},
        "total_sek": 1596,
        "oldest_expense_date": "2026-09-02",
      },
      {
        "key": "owner:jakob",
        "employee_id": None,
        "claimant_name": "Jakob",
        "liability_account": "2893",
        "claim_count": 2,
        "claim_ids": {c1, c4},
        "total_sek": 1240.1,
        "oldest_expense_date": "2026-09-03",
      },
    ]

  async def test_a_claim_on_a_salary_run_is_no_payout_to_make(self, work: Work, worklist_log: LogLines) -> None:
    anna, erik = str(uuid4()), str(uuid4())
    on_payslip = await work.claim("Anna Berg", 250, "2026-09-02", anna)
    await work.claim("Anna Berg", 400, "2026-09-06", anna)
    eriks = await work.claim("Erik Ek", 150, "2026-09-04", erik)
    run = await work.insert("salary_runs", period_year=2026, period_month=9, payment_date="2026-09-25", status="draft")
    row = {"salary_run_id": run, "employment_degree": 100, "monthly_salary": 30000, "salary_type": "monthly"}
    member = await work.insert("salary_run_employees", employee_id=anna, **row)
    for claim in (on_payslip, eriks):
      line = {"item_type": "expense_reimbursement", "description": "Utlägg", "amount": 100}
      await work.insert("salary_line_items", salary_run_employee_id=member, source_expense_claim_id=claim, **line)
    [person] = await read(work, "list_expense_payouts_due")
    assert (person["claimant_name"], person["claim_count"], person["total_sek"]) == ("Anna Berg", 1, 400)
    # Without the payslip lines nobody is offered a payout on a guess.
    async with work.unreadable("salary_line_items"):
      assert await read(work, "list_expense_payouts_due") == []
    assert [message for message, _ in worklist_log.errors] == ["worklist count failed: expense_payout"]


class TestSkattekontoPayment:
  TODAY = "2026-09-08"
  FETCHED = datetime(2025, 9, 8, 2, 53, 20, tzinfo=UTC)

  async def charge(self, work: Work, amount: Any, due_date: str | None = "2026-09-12", **columns: Any) -> None:
    row = {"transaktionsdatum": "2026-09-12", "forfallodatum": due_date, "transaktionstext": "Moms", "status": "upcoming", "dedup_key": str(uuid4())}
    await work.insert("skattekonto_transactions", belopp_skatteverket=Decimal(str(amount)), **{**row, **columns})

  async def saldo(self, work: Work, amount: Any) -> None:
    value = {"saldo": {"saldoSkatteverket": amount}, "fetchedAt": int(self.FETCHED.timestamp() * 1000)}
    await work.insert("extension_data", extension_id="skatteverket", key="skattekonto_balance_snapshot", value=value)

  async def company(self, work: Work, org_number: str | None = "554466-8808", entity_type: str = "aktiebolag") -> None:
    await work.settings(org_number=org_number, entity_type=entity_type)
    await work.session.execute(
      text("UPDATE companies SET org_number = :o, entity_type = :e WHERE id = :c"), {"o": org_number, "e": entity_type, "c": work.company_id}
    )

  _days = 0

  async def paid(self, work: Work, status: str, amount: Any, *, executed_at: str | None = None, signing_minutes: int | None = None) -> None:
    batch = None
    if signing_minutes is not None:
      started = (datetime.now(UTC) - timedelta(minutes=signing_minutes)).isoformat()
      row = {"provider": "open_payments", "signing_target": "payment", "order_count": 1, "total_amount": 1, "currency": "SEK", "status": "awaiting_signature"}
      batch = await work.insert("payment_order_batches", signing_started_at=started, **row)
    skattekonto = {"purpose": "skattekonto", "supplier_invoice_id": None, "payee_source": "skatteverket", "reference_type": "ocr"}
    payee = {"payee_bankgiro": "50501055", "payee_name": "Skatteverket", "reference": "1655446688087"}
    self._days += 1
    day = f"2026-09-{self._days:02}"
    await work.payment_order(status, amount=Decimal(str(amount)), requested_execution_date=day, executed_at=executed_at, batch_id=batch, **skattekonto, **payee)

  async def payment(self, work: Work) -> Any:
    return await read(work, "list_skattekonto_payment_due", self.TODAY)

  async def test_the_shortfall_on_the_next_due_date_with_bankgiro_and_ocr(self, work: Work) -> None:
    await self.company(work)
    await self.charge(work, -9000, "2026-10-12")
    await self.charge(work, "-12000.50")
    # Skatteverket draws an ignored row all the same.
    await self.charge(work, -3000, is_ignored=True)
    # Already drawn: book_skattekonto's.
    await self.charge(work, -500, "2026-09-01")
    await self.charge(work, -500, status="booked")
    await self.saldo(work, 4000.25)
    expected = {
      "due": "2026-09-12",
      "charge": Decimal("15000.5"),
      "balance": Decimal("4000.25"),
      "amount": Decimal("11000.25"),
      "count": 2,
      "ocr": "1655446688087",
      "bankgiro": "5050-1055",
    }
    assert await self.payment(work) == expected
    assert await service.list_skattekonto_payment_due(work.session, work.company_id, self.TODAY) == expected

  async def test_nothing_is_due_without_a_charge_or_when_the_saldo_covers_it(self, work: Work) -> None:
    await self.company(work)
    await self.charge(work, -500, "2026-09-01")
    assert await self.payment(work) is None
    await self.charge(work, -12000)
    await self.charge(work, -3000)
    assert (await self.payment(work))["amount"] == 15000
    await self.saldo(work, 15000)
    assert await self.payment(work) is None

  @pytest.mark.parametrize(("saldo", "balance", "amount"), [(None, None, 2500), (-250, -250, 2750), ("nej", None, 2500)])
  async def test_without_a_saldo_the_whole_charge_and_a_debt_adds_to_it(self, work: Work, saldo: Any, balance: Any, amount: int) -> None:
    await self.company(work)
    await self.charge(work, -2500, None)
    if saldo is not None:
      await self.saldo(work, saldo)
    found = await self.payment(work)
    assert (found["due"], found["charge"], found["balance"], found["amount"], found["count"]) == ("2026-09-12", 2500, balance, amount, 1)

  @pytest.mark.parametrize(("org_number", "entity_type", "ocr"), [("800374-0118", "enskild_firma", "1980037401181"), (None, "aktiebolag", None)])
  async def test_the_ocr_follows_the_legal_form_and_the_row_stands_without_one(
    self, work: Work, org_number: str | None, entity_type: str, ocr: str | None
  ) -> None:
    await self.company(work, org_number, entity_type)
    await self.charge(work, -1000)
    found = await self.payment(work)
    assert (found["amount"], found["ocr"], found["bankgiro"]) == (1000, ocr, "5050-1055")

  async def test_the_bank_payments_the_saldo_cannot_show_yet_are_taken_off(self, work: Work, worklist_log: LogLines) -> None:
    await self.company(work)
    await self.charge(work, -15000)
    await self.saldo(work, 4000)
    # Its BankID started five minutes ago: the signing can still finish.
    await self.paid(work, "awaiting_signature", "3000.25", signing_minutes=5)
    await self.paid(work, "approved", 1000)
    await self.paid(work, "executed", 2000, executed_at="2025-09-08T09:00:00Z")
    # Executed before the saldo was fetched: it holds it. A draft pays nothing.
    await self.paid(work, "executed", 500, executed_at="2025-09-07T09:00:00Z")
    await self.paid(work, "draft", 700)
    await work.payment_order("accepted", amount=900)
    assert (await self.payment(work))["amount"] == Decimal("4999.75")
    async with work.unreadable("FROM payment_orders"):
      assert (await self.payment(work))["amount"] == 11000
    assert [message for message, _ in worklist_log.errors] == ["worklist count failed: skattekonto_payment_due"]

  async def test_a_signing_nobody_finished_covers_nothing(self, work: Work) -> None:
    await self.company(work)
    await self.charge(work, -1000)
    await self.saldo(work, 250)
    await self.paid(work, "awaiting_signature", 750, signing_minutes=UNANSWERED_SIGNING_MINUTES + 1)
    assert (await self.payment(work))["amount"] == 750
    await self.paid(work, "submitted", 750)
    assert await self.payment(work) is None

  async def test_without_a_saldo_an_executed_payment_covers_nothing(self, work: Work) -> None:
    await self.company(work)
    await self.charge(work, -2500)
    await self.paid(work, "accepted", 1000)
    await self.paid(work, "executed", 2500, executed_at="2026-09-07T09:00:00Z")
    assert (await self.payment(work))["amount"] == 1500
