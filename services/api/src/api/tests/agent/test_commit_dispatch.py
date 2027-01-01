"""commit_pending_operation itself: the gates before the claim, the claim, and the status an approval ends in. Ports of
src/lib/pending-operations/__tests__/{commit-authorization-recoverable,commit-capability-gate,commit-decision-receipt,commit-double-approval,
commit-unattended-limit,commit-web-only-approval,registered-operation-executor,failed-partial,fixable-invoice-refusals,package-start-gate,
package-switch-executor}.test.ts."""

from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from api.agent import service
from api.agent.commit_scope import committing_agent_reason
from api.agent.pending.commit import dispatch, invoice_send
from api.agent.pending.errors import PartialCommitError
from api.bookkeeping.actor_context import get_actor
from api.companies.modules.package_gate import package_off_refusal
from api.reconciliation import db
from api.tests.agent.commit_world import KEY, PERSON, CommitWorld
from api.tests.agent.conftest import Calls, set_role
from api.tests.salary.conftest import insert_run

pytestmark = pytest.mark.asyncio

MISSING = "00000000-0000-4000-8000-000000000000"
LIMIT = "UNATTENDED_COMMIT_LIMIT_EXCEEDED"
WEB_ONLY = "COLLECTION_ATTESTATION_WEB_ONLY"


def key(limit: int | None) -> dict[str, Any]:
  return {**KEY, "unattended_commit_limit": limit}


@pytest.fixture
def executor(monkeypatch: pytest.MonkeyPatch) -> Calls:
  """Stands in for the executor of every operation these tests approve: reaching it is getting past the gates."""
  executor = Calls({"data": {"reached": True}})
  monkeypatch.setattr(dispatch, "EXECUTORS", dict.fromkeys(dispatch.EXECUTORS, executor))
  return executor


class TestAuthorizationRefusal:
  @pytest.fixture
  def refused(self, monkeypatch: pytest.MonkeyPatch) -> Any:
    def refused(**answer: Any) -> Calls:
      executor = Calls(answer)
      monkeypatch.setattr(dispatch, "EXECUTORS", {**dispatch.EXECUTORS, "bulk_book_transactions": executor})
      return executor

    return refused

  async def test_releases_the_claim_on_an_authorization_refusal_and_reports_it(self, world: CommitWorld) -> None:
    await world.chart("1930", "3001")
    rows = [await world.transaction(100) for _ in range(3)]
    lines = [{"account_number": "1930", "debit_amount": 300, "credit_amount": 0}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 300}]
    params = {"tx_ids": rows, "existing_journal_entry_id": None, "new_entry": {"description": "Dagskassa", "lines": lines}}
    operation_id = await world.stage("bulk_book_transactions", params)
    operation = await world.read(operation_id)
    await world.execute("DELETE FROM company_members WHERE company_id = :c", c=world.company)
    approved = await world.commit(operation_id, operation)
    assert approved.refusal == (403, "BULK_BOOK_UNAUTHORIZED", "pending")
    assert (approved.result["status"], approved.result["operation_status"]) == ("failed", "pending")
    assert await world.count("journal_entries") == 0

  async def test_books_as_the_approver(self, world: CommitWorld) -> None:
    await world.chart("1930", "3001")
    rows = [await world.transaction(100) for _ in range(3)]
    lines = [{"account_number": "1930", "debit_amount": 300, "credit_amount": 0}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 300}]
    data = await world.done(
      "bulk_book_transactions", {"tx_ids": rows, "existing_journal_entry_id": None, "new_entry": {"description": "Dagskassa", "lines": lines}}
    )
    entry = await world.row("journal_entries", data["journal_entry_id"])
    assert (entry["status"], str(entry["user_id"])) == ("posted", str(world.tenant.user_id))
    linked = await db.rows(world.session, "SELECT transaction_id FROM transaction_voucher_links WHERE journal_entry_id = :e", {"e": entry["id"]})
    assert {str(link["transaction_id"]) for link in linked} == set(rows)

  async def test_an_input_error_consumes_the_operation(self, world: CommitWorld, refused: Any) -> None:
    refused(error="Raderna stämmer inte.", errorCode="BULK_BOOK_INVALID_PAYLOAD", status=400)
    approved = await world.approve("bulk_book_transactions")
    assert approved.refusal == (400, "BULK_BOOK_INVALID_PAYLOAD", "rejected")
    assert approved.row["rejection_category"] == "failed"
    assert approved.row["result_data"] == {"error": "Raderna stämmer inte.", "http_status": 400, "error_code": "BULK_BOOK_INVALID_PAYLOAD"}


class TestCapabilityGate:
  @pytest.fixture
  def capability(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    capability = Calls(False)
    monkeypatch.setattr(dispatch, "has_capability", capability)
    return capability

  @pytest.mark.parametrize(("operation_type", "needs"), [("send_invoice", "email_send"), ("submit_vat_declaration", "skatteverket")])
  async def test_blocks_a_paid_operation_the_company_is_not_entitled_to(
    self, world: CommitWorld, executor: Calls, capability: Calls, operation_type: str, needs: str
  ) -> None:
    approved = await world.approve(operation_type)
    assert approved.refusal == (403, "capability_blocked", "pending")
    assert capability.seen[0][0][1:] == (world.company, needs)
    assert executor.seen == []

  @pytest.mark.parametrize("operation_type", ["send_invoice", "send_payslips", "submit_vat_declaration"])
  async def test_blocks_a_sandbox_though_its_trial_holds_the_capability(
    self, world: CommitWorld, executor: Calls, capability: Calls, monkeypatch: pytest.MonkeyPatch, operation_type: str
  ) -> None:
    capability.result = True
    monkeypatch.setattr(dispatch, "is_sandbox_company", Calls(True))
    approved = await world.approve(operation_type)
    assert approved.refusal == (403, "sandbox_blocked", "pending")
    assert executor.seen == []

  async def test_does_not_consult_the_gate_for_a_free_operation(self, world: CommitWorld, executor: Calls, capability: Calls) -> None:
    await world.done("create_customer", {"name": "x"})
    assert (capability.seen, len(executor.seen)) == ([], 1)


@pytest.mark.usefixtures("session")
class TestDecisionReceipt:
  APPROVER = {"type": "service_account", "label": "Attestharness", "unattended_commit_limit": None}

  @pytest.fixture
  def post_voucher(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> Calls:
    """An executor that posts one verifikat."""

    async def post(_approval: Any) -> dict[str, Any]:
      return {"data": {"journal_entry_id": await world.voucher(("1930", 100, 0), ("3001", 0, 100))}}

    executor = Calls(post)
    monkeypatch.setattr(dispatch, "EXECUTORS", {**dispatch.EXECUTORS, "create_voucher": executor})
    return executor

  async def receipts(self, world: CommitWorld) -> list[dict[str, Any]]:
    return await db.rows(world.session, "SELECT * FROM suggestion_log WHERE company_id = :c", {"c": world.company})

  async def test_one_for_the_voucher_the_approval_posted(self, world: CommitWorld, post_voucher: Calls) -> None:
    approved = await world.approve("create_voucher", {"amount": 100}, commit_method="api_key", actor=self.APPROVER)
    (receipt,) = await self.receipts(world)
    entry_id = approved.data["journal_entry_id"]
    assert (receipt["kind"], str(receipt["pending_operation_id"]), receipt["outcome"], receipt["acted_on"]) == ("operation", approved.id, "accepted", 0)
    assert (receipt["actor_type"], str(receipt["resolved_by"])) == ("service_account", str(world.tenant.user_id))
    assert receipt["final"] == {"journal_entry_id": entry_id, "journal_entry_ids": [entry_id], "operation_type": "create_voucher"}
    assert receipt["policy_version"] == "staged-approval.1;approver=credential;unattended_limit=none"
    assert receipt["confidence_band"] == "direct"
    assert receipt["agent_reason"] is None

  async def test_keeps_the_stagers_reason_visible_to_every_door_the_executor_reaches(self, world: CommitWorld, post_voucher: Calls) -> None:
    reason = "Opening balance from the 2025 SIE file the user uploaded; 1930 matches the bank statement."
    post, seen = post_voucher.result, []

    async def watched(approval: Any) -> Any:
      seen.append(committing_agent_reason())
      return await post(approval)

    post_voucher.result = watched
    approved = await world.approve("create_voucher", row={"agent_reason": reason})
    (receipt,) = await self.receipts(world)
    assert (seen, receipt["agent_reason"], str(receipt["pending_operation_id"])) == ([reason], reason, approved.id)

  async def test_a_person_approving_in_the_app_is_review(self, world: CommitWorld, post_voucher: Calls) -> None:
    await world.approve("create_voucher")
    (receipt,) = await self.receipts(world)
    assert (receipt["actor_type"], receipt["policy_version"], receipt["confidence_band"]) == ("user", "staged-approval.1;approver=person", "review")

  async def test_still_commits_when_the_receipt_cannot_be_written(self, world: CommitWorld, post_voucher: Calls) -> None:
    await world.execute("ALTER TABLE suggestion_log ADD CONSTRAINT refuse_all CHECK (false) NOT VALID")
    approved = await world.approve("create_voucher")
    assert (approved.result["status"], approved.row["status"], await self.receipts(world)) == ("committed", "committed", [])

  async def test_none_when_the_approval_did_not_commit(self, world: CommitWorld, post_voucher: Calls) -> None:
    post_voucher.result = {"error": "Perioden är låst.", "errorCode": "PERIOD_LOCKED", "status": 400}
    approved = await world.approve("create_voucher")
    assert (approved.result["status"], await self.receipts(world)) == ("failed", [])

  async def test_once_when_the_approval_is_resent(self, world: CommitWorld, post_voucher: Calls) -> None:
    operation_id = await world.stage("create_voucher")
    first_read = await world.read(operation_id)
    assert (await world.commit(operation_id, first_read)).result["status"] == "committed"
    # The retry carries the operation as the client first read it: pending.
    retry = await world.commit(operation_id, first_read)
    assert (retry.result["status"], retry.result["http_status"], retry.row["status"]) == ("failed", 409, "committed")
    assert "operation_status" not in retry.result
    assert (len(post_voucher.seen), len(await self.receipts(world))) == (1, 1)


class TestOneCommitPerOperation:
  async def test_an_approval_resent_after_the_commit_runs_nothing(self, world: CommitWorld, executor: Calls) -> None:
    operation_id = await world.stage("ignore_transaction")
    first_read = await world.read(operation_id)
    assert (await world.commit(operation_id, first_read)).row["status"] == "committed"
    retry = await world.commit(operation_id, first_read)
    assert (retry.result["status"], retry.result["http_status"], len(executor.seen)) == ("failed", 409, 1)

  async def test_an_operation_another_approval_holds_is_left_alone(self, world: CommitWorld, executor: Calls) -> None:
    operation_id = await world.stage("ignore_transaction")
    first_read = await world.read(operation_id)
    await world.execute("UPDATE pending_operations SET status = 'committing' WHERE id = CAST(:id AS uuid)", id=operation_id)
    loser = await world.commit(operation_id, first_read)
    assert (loser.result["http_status"], loser.row["status"], executor.seen) == (409, "committing", [])

  @pytest.mark.parametrize("actor", ["cron", "system"])
  async def test_only_a_person_approves(self, world: CommitWorld, executor: Calls, actor: str) -> None:
    approved = await world.approve("ignore_transaction", actor={"type": actor})
    assert approved.refusal == (403, "PENDING_OPERATION_SYSTEM_APPROVAL_FORBIDDEN", "pending")
    assert (approved.result["operation_status"], executor.seen) == ("pending", [])


@pytest.mark.usefixtures("executor")
class TestUnattendedCommitLimit:
  async def voucher(self, world: CommitWorld, amount: int = 50000, **how: Any) -> Any:
    return await world.approve("create_voucher", row={"preview_data": {"total_debit": amount}}, **how)

  async def test_refuses_an_amount_above_the_keys_ceiling_and_leaves_it_pending(self, world: CommitWorld) -> None:
    approved = await self.voucher(world, actor=key(10000))
    assert approved.refusal == (403, LIMIT, "pending")
    assert (approved.result["status"], approved.result["operation_status"]) == ("failed", "pending")
    assert approved.result["unattended_limit"] == {"attempted": 50000, "limit": 10000}
    assert "godkännande" in approved.result["error"]

  @pytest.mark.parametrize("actor", [PERSON, key(None), None])
  async def test_never_fires_for_a_person_a_key_without_a_ceiling_or_no_actor(self, world: CommitWorld, actor: Any) -> None:
    assert (await self.voucher(world, actor=actor)).result["status"] == "committed"

  async def test_lets_an_amount_at_the_ceiling_through(self, world: CommitWorld) -> None:
    assert (await self.voucher(world, 10000, actor=key(10000))).result["status"] == "committed"

  async def test_lets_an_operation_with_no_price_through(self, world: CommitWorld) -> None:
    approved = await world.approve("reconciliation_match", row={"preview_data": {"pair_count": 9}}, actor=key(100))
    assert approved.result["status"] == "committed"

  @pytest.mark.parametrize(
    ("operation_type", "preview"),
    [
      ("link_transaction_journal_entry", {"transaction_amount": 250000}),
      ("bulk_book_transactions", {"tx_sum": 250000}),
      ("link_supplier_invoice_voucher", {"payment_amount": 250000}),
      ("match_batch_allocate", {"total_allocated": 250000}),
      ("mark_invoice_paid", {"total": 250000}),
      ("categorize_transaction", {"amount": -19000}),
      ("create_supplier_invoice_from_inbox", {"total": 19000}),
    ],
  )
  async def test_prices_every_settlement_and_batch(self, world: CommitWorld, operation_type: str, preview: dict[str, Any]) -> None:
    approved = await world.approve(operation_type, row={"preview_data": preview}, actor=key(10000))
    assert approved.refusal == (403, LIMIT, "pending")

  async def test_runs_the_executor_without_the_ceiling_once_priced(self, world: CommitWorld, executor: Calls) -> None:
    seen: list[Any] = []

    async def look(_approval: Any) -> dict[str, Any]:
      seen.append(get_actor())
      return {"data": {}}

    executor.result = look
    await self.voucher(world, actor=key(100000))
    (actor,) = seen
    assert (actor.type, actor.label, actor.unattended_commit_limit, str(actor.user_id)) == (*KEY.values(), None, str(world.tenant.user_id))


@pytest.mark.usefixtures("executor")
class TestAttestLimit:
  @pytest.fixture
  def cap(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    cap = Calls(20000)
    monkeypatch.setattr(dispatch, "personal_attest_cap", cap)
    return cap

  async def attest(self, world: CommitWorld, actor: Any) -> Any:
    return await world.approve("approve_supplier_invoice", {"supplier_invoice_id": "si-1"}, row={"preview_data": {"total_sek": 30000}}, actor=actor)

  @pytest.mark.parametrize(("ceiling", "limit"), [(None, 20000), (10000, 10000), (50000, 20000)])
  async def test_caps_a_key_by_the_lower_of_its_ceiling_and_the_persons_limit(self, world: CommitWorld, cap: Calls, ceiling: int | None, limit: int) -> None:
    approved = await self.attest(world, key(ceiling))
    assert approved.refusal == (403, LIMIT, "pending")
    assert approved.result["unattended_limit"] == {"attempted": 30000, "limit": limit}
    assert cap.seen[-1][0][1:] == (world.company, str(world.tenant.user_id), "si-1")

  async def test_asks_nothing_for_a_person_or_for_another_operation(self, world: CommitWorld, cap: Calls) -> None:
    cap.result = 1
    assert (await self.attest(world, PERSON)).result["status"] == "committed"
    assert (await world.approve("create_voucher", row={"preview_data": {"total_debit": 5}}, actor=key(None))).result["status"] == "committed"
    assert cap.seen == []

  async def test_without_levels_the_keys_own_ceiling_is_all_there_is(self, world: CommitWorld, cap: Calls) -> None:
    cap.result = None
    assert (await self.attest(world, key(None))).result["status"] == "committed"


class TestWebOnlyApproval:
  HANDOVER = {"invoice_id": "inv-1", "expected_remaining": 1250}
  ESCALATION = {"invoice_id": "inv-1", "action": "approve_step"}
  BATCH = {"batch_date": "2026-10-07", "items": [], "excluded": []}
  BY_KEY = {"commit_method": "api_key", "actor": KEY}

  async def test_refuses_a_handover_approved_through_a_key(self, world: CommitWorld) -> None:
    approved = await world.approve("open_collection_case", self.HANDOVER, **self.BY_KEY)
    assert approved.refusal == (403, WEB_ONLY, "pending")
    assert approved.result["operation_status"] == "pending"

  async def test_refuses_an_escalation_in_a_bulk_approval_and_without_any_approver(self, world: CommitWorld) -> None:
    for how in ({"commit_method": "bulk_accept"}, {"commit_method": None, "actor": None}):
      assert (await world.approve("collection_case_action", self.ESCALATION, **how)).refusal == (403, WEB_ONLY, "pending")

  async def test_lets_a_key_approve_an_action_that_only_serves_the_case(self, world: CommitWorld) -> None:
    approved = await world.approve("collection_case_action", {**self.ESCALATION, "action": "pause"}, **self.BY_KEY)
    assert approved.result.get("code") != WEB_ONLY

  async def test_refuses_the_daily_batch_through_a_key_or_a_bulk_approval(self, world: CommitWorld) -> None:
    operation_id = await world.stage("collections_daily_batch", self.BATCH)
    for how in (self.BY_KEY, {"commit_method": "bulk_accept"}):
      assert (await world.commit(operation_id, **how)).refusal == (403, WEB_ONLY, "pending")

  async def test_refuses_the_daily_batch_from_a_person_who_is_no_administrator_before_the_claim(self, world: CommitWorld) -> None:
    await set_role(world.session, world.tenant, "member")
    assert (await world.approve("collections_daily_batch", self.BATCH)).refusal == (403, "COLLECTION_BATCH_ADMIN_ONLY", "pending")

  async def test_passes_a_person_in_the_app_on_to_the_commit(self, world: CommitWorld) -> None:
    assert (await world.approve("open_collection_case", {**self.HANDOVER, "invoice_id": MISSING})).result.get("code") != WEB_ONLY


class TestRegisteredOperation:
  async def test_runs_for_real_and_answers_its_data(self, world: CommitWorld) -> None:
    data = await world.done("create_dimension", {"name": "Avdelning"})
    assert (data["dimension"]["sie_dim_no"], data["dimension"]["name"]) == (20, "Avdelning")
    assert await world.count("dimensions", "sie_dim_no = 20") == 1

  async def test_answers_the_registry_code_when_it_refuses(self, world: CommitWorld) -> None:
    await world.done("create_dimension", {"name": "Avdelning", "sie_dim_no": 20})
    approved = await world.approve("create_dimension", {"name": "Avdelning", "sie_dim_no": 20})
    assert (approved.result["status"], approved.refusal) == ("rejected", (409, "DIMENSION_NUMBER_TAKEN", "rejected"))
    assert approved.result["error"].startswith("Dimension 20 finns redan")
    assert approved.row["result_data"]["auto_rejected"] is True

  async def test_validates_the_staged_params_again(self, world: CommitWorld) -> None:
    approved = await world.approve("create_dimension", {"name": ""})
    assert (approved.result["status"], approved.result["code"]) == ("failed", "VALIDATION_ERROR")
    assert await world.count("dimensions") == 0

  async def test_refuses_a_sub_dimension_whose_parent_left_after_staging(self, world: CommitWorld) -> None:
    approved = await world.approve("create_dimension", {"name": "Kampanj", "parent_sie_dim_no": 30})
    assert (approved.result["status"], approved.refusal) == ("failed", (400, "DIMENSION_PARENT_INVALID", "rejected"))
    assert approved.result["error"].startswith("Överordnad dimension 30")
    assert await world.count("dimensions", "name = 'Kampanj'") == 0


class TestFailedPartial:
  async def test_names_the_verifikat_that_stands_after_a_409(self, world: CommitWorld, executor: Calls) -> None:
    executor.result = {"error": "Redan betald.", "status": 409, "partialPostedIds": {"payment_journal_entry_id": "je-pay"}}
    approved = await world.approve("match_transaction_invoice")
    assert (approved.result["status"], approved.refusal) == ("failed", (409, "partial_commit", "failed_partial"))
    assert "auto_rejected" not in approved.result
    assert approved.data == {"posted_ids": {"payment_journal_entry_id": "je-pay"}}
    assert approved.row["result_data"] == {"error": "Redan betald.", "http_status": 409, "posted_ids": {"payment_journal_entry_id": "je-pay"}}

  async def test_keeps_what_was_posted_before_a_partial_commit_was_raised(self, world: CommitWorld, executor: Calls) -> None:
    async def post(_approval: Any) -> Any:
      raise PartialCommitError("Kunde inte länka fakturan", {"journal_entry_id": await world.voucher(("1930", 100, 0), ("3001", 0, 100))})

    executor.result = post
    approved = await world.approve("match_transaction_invoice")
    assert approved.refusal == (500, "partial_commit", "failed_partial")
    assert await world.count("journal_entries", "status = 'posted'") == 1
    assert approved.row["result_data"]["posted_ids"] == approved.data["posted_ids"]

  async def test_undoes_what_a_failing_executor_wrote(self, world: CommitWorld, executor: Calls) -> None:
    async def post(_approval: Any) -> Any:
      await world.voucher(("1930", 100, 0), ("3001", 0, 100))
      raise RuntimeError("connection reset")

    executor.result = post
    approved = await world.approve("match_transaction_invoice")
    assert (approved.result["status"], approved.refusal) == ("failed", (500, None, "rejected"))
    assert approved.row["rejection_category"] == "failed"
    assert approved.row["result_data"] == {"error": "connection reset", "threw": True}
    assert await world.count("journal_entries") == 0

  async def test_a_refusal_with_nothing_posted_is_a_clean_rejection(self, world: CommitWorld, executor: Calls) -> None:
    executor.result = {"error": "Betalningen kunde inte bokföras.", "errorCode": "INVOICE_PAID_BOOK_FAILED", "status": 500}
    approved = await world.approve("match_transaction_invoice")
    assert approved.refusal == (500, "INVOICE_PAID_BOOK_FAILED", "rejected")
    assert approved.row["result_data"]["http_status"] == 500


class TestFixableInvoiceRefusal:
  """What the person fixes around the proposal keeps it pending, in the app approval only."""

  FIXABLE = [
    ("INVOICE_NUMBER_SERIES_BEHIND", 409),
    ("INVOICE_SEND_PAYMENT_ACCOUNT_MISSING", 400),
    ("INVOICE_SEND_VAT_NUMBER_MISSING", 400),
  ]
  SERIES_BEHIND = "Nummerserien har redan nummer 120. Ställ in Nästa fakturanummer på 121 eller högre."

  async def mark_sent(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch, code: str, **how: Any) -> Any:
    behind = {"message_sv": self.SERIES_BEHIND, "details": {"prefix": "", "highest_number": 120, "first_allowed": 121}}
    refusal = {"message_sv": None, "details": None, **(behind if code == "INVOICE_NUMBER_SERIES_BEHIND" else {})}
    issue = Calls(SimpleNamespace(ok=False, error_code=code, journal_entry_id=None, partial_failures=[], error=None, **refusal))
    monkeypatch.setattr(invoice_send, "issue_and_book_invoice", issue)
    invoice = await world.invoice(status="draft", invoice_number=None)
    return await world.approve("mark_invoice_sent", {"invoice_id": invoice}, **how)

  @pytest.mark.parametrize(("code", "status"), FIXABLE)
  async def test_keeps_the_proposal_pending_in_the_app(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch, code: str, status: int) -> None:
    approved = await self.mark_sent(world, monkeypatch, code, keep_fixable_refusals=True)
    assert (approved.result["status"], approved.refusal) == ("failed", (status, code, "pending"))
    if code == "INVOICE_NUMBER_SERIES_BEHIND":
      assert approved.result["error"] == self.SERIES_BEHIND

  @pytest.mark.parametrize("code", [code for code, _ in FIXABLE])
  async def test_closes_it_for_every_other_door(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    approved = await self.mark_sent(world, monkeypatch, code, commit_method="bulk_accept")
    assert (approved.result["code"], approved.row["status"]) == (code, "rejected")

  async def test_a_refusal_not_on_the_list_closes_it_in_the_app_too(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    approved = await self.mark_sent(world, monkeypatch, "INVOICE_MARK_SENT_RACE", keep_fixable_refusals=True)
    assert (approved.result["status"], approved.refusal) == ("rejected", (409, None, "rejected"))

  @pytest.mark.parametrize(("how", "status"), [({"keep_fixable_refusals": True}, "pending"), ({"commit_method": "api_key", "actor": KEY}, "rejected")])
  async def test_a_send_without_payment_details_is_refused_before_a_number(
    self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch, how: dict[str, Any], status: str
  ) -> None:
    monkeypatch.setattr(dispatch, "has_capability", Calls(True))
    monkeypatch.setattr(invoice_send, "get_email_service", lambda: SimpleNamespace(is_configured=lambda: True))
    customer = await world.customer(email="kund@example.se")
    invoice = await world.invoice(status="draft", invoice_number=None, customer_id=UUID(customer))
    await world.settings(bankgiro=None, company_name="Test AB")
    approved = await world.approve("send_invoice", {"invoice_id": invoice}, **how)
    assert approved.refusal == (400, "INVOICE_SEND_PAYMENT_ACCOUNT_MISSING", status)
    row = await world.row("invoices", invoice)
    assert (row["status"], row["invoice_number"]) == ("draft", None)


class TestPackageStartGate:
  @pytest.fixture
  def gate(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    gate = Calls(None)
    monkeypatch.setattr(dispatch, "package_start_refusal", gate)
    return gate

  async def test_refuses_a_staged_salary_run_while_lon_is_off_and_leaves_it_unclaimed(self, world: CommitWorld, executor: Calls, gate: Calls) -> None:
    gate.result = package_off_refusal("payroll", "turned_off_by_company")
    approved = await world.approve("create_salary_run")
    assert (approved.refusal, approved.result["operation_status"]) == ((409, "PACKAGE_OFF", "pending"), "pending")
    assert approved.result["error"].endswith("Slå på Lön under Anpassa.")
    assert gate.seen[0][0][1:] == (world.company, "payroll")
    assert executor.seen == []

  async def test_asks_about_the_package_an_operation_backed_start_belongs_to(self, world: CommitWorld, gate: Calls) -> None:
    gate.result = package_off_refusal("expenses", "off_in_profile")
    assert (await world.approve("create_expense_claim")).refusal == (409, "PACKAGE_OFF", "pending")
    assert gate.seen[0][0][1:] == (world.company, "expenses")

  @pytest.mark.usefixtures("executor")
  async def test_never_asks_when_the_approval_settles_open_work(self, world: CommitWorld, gate: Calls) -> None:
    for operation_type in ("book_salary_run", "mark_invoice_paid", "generate_agi", "disable_package"):
      await world.approve(operation_type)
    assert gate.seen == []


class TestPackageSwitch:
  """enable_package and disable_package."""

  def params(self, direction: str = "enable") -> dict[str, Any]:
    return {"package_id": "payroll", "source": "suggestion", "suggestion_key": f"{direction}_package:payroll"}

  async def choice(self, world: CommitWorld) -> dict[str, Any]:
    sql = "SELECT * FROM company_capability_config WHERE company_id = :c AND capability_key = 'package:payroll'"
    return await db.one(world.session, sql, {"c": world.company}) or {}

  async def test_switches_the_package_on_as_the_approver_and_the_credential(self, world: CommitWorld) -> None:
    approved = await world.approve("enable_package", self.params(), commit_method="api_key", actor={"type": "api_key", "label": "Claude"})
    stored = await self.choice(world)
    assert approved.data == {
      "package_id": "payroll",
      "package_name": "Lön",
      "enabled": True,
      "changed": True,
      "capability_config_id": UUID(str(stored["id"])),
      "decided_at": approved.data["decided_at"],
      "winding_down": False,
      "open_obligations": [],
    }
    assert (stored["enabled"], stored["source"], UUID(str(stored["decided_by"]))) == (True, "suggestion", world.tenant.user_id)
    assert (stored["decided_actor_type"], stored["decided_actor_label"], str(stored["pending_operation_id"])) == ("api_key", "Claude", approved.id)
    assert approved.row["status"] == "committed"
    # The same choice once more writes nothing.
    assert (await world.done("enable_package", self.params()))["changed"] is False
    assert await world.count("audit_log", "table_name = 'company_capability_config'") == 1

  async def test_switches_off_with_something_open_and_names_it(self, world: CommitWorld) -> None:
    await insert_run(world.session, world.company, world.tenant.user_id)
    data = await world.done("disable_package", self.params("disable"))
    assert (data["enabled"], data["winding_down"], data["open_obligations"]) == (False, True, ["open_salary_runs"])
    assert (await self.choice(world))["enabled"] is False

  async def test_a_refusal_for_what_is_open_says_so(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """No rule refuses for it since packages wind down; the answer's handling is kept, as Accounted keeps it."""
    refusal = {"ok": False, "code": "PACKAGE_HAS_OPEN_OBLIGATIONS", "obligations": ["active_employees"]}
    monkeypatch.setattr(service, "set_company_package_choice", Calls(refusal))
    approved = await world.approve("disable_package", self.params("disable"))
    assert (approved.result["status"], approved.refusal) == ("rejected", (409, "PACKAGE_HAS_OPEN_OBLIGATIONS", "rejected"))
    assert approved.result["error"] == "Lön kan inte stängas av medan det finns aktiva anställda."
    assert approved.data == {"obligations": ["active_employees"]}
    assert approved.row["rejection_category"] == "failed"

  async def test_hands_a_non_admins_approval_back(self, world: CommitWorld) -> None:
    await set_role(world.session, world.tenant, "member")
    assert (await world.approve("enable_package", self.params())).refusal == (403, "PACKAGE_SWITCH_ADMIN_REQUIRED", "pending")
    assert await self.choice(world) == {}

  async def test_never_lets_a_service_accounts_own_key_decide(self, world: CommitWorld) -> None:
    approved = await world.approve("enable_package", self.params(), commit_method="api_key", actor={"type": "service_account", "label": "Nattlig synk"})
    assert approved.refusal == (403, "PACKAGE_SWITCH_NEEDS_PERSON", "pending")
    assert await self.choice(world) == {}

  async def test_refuses_a_package_that_is_not_switchable(self, world: CommitWorld) -> None:
    approved = await world.approve("disable_package", {"package_id": "bookkeeping"})
    assert (approved.result["status"], approved.result["http_status"], approved.row["status"]) == ("failed", 400, "rejected")
    assert await world.count("company_capability_config", "capability_key LIKE 'package:%'") == 0
