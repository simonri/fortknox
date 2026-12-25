"""Port of src/lib/supplier-invoices/__tests__/attest-service.test.ts (33), ported early by purchasing.api.07.

The TS asserted the RPC calls; here the company, its policy, limits and invoices are rows and the trail, the marker, the
links and the policy are read back. The registrant's mail is recorded as the TS mocked it.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.events.bus import event_bus
from api.models.user import User
from api.supplier_invoices import attest_policy_read, attest_service
from api.supplier_invoices.attest_decision_notify import AttestDecisionBatch
from api.supplier_invoices.attest_policy import NO_ATTEST_POLICY
from api.supplier_invoices.attest_policy_read import load_attest_blocked_invoice_ids, load_attest_policy, load_company_attests_supplier_invoices
from api.supplier_invoices.attest_service import (
  AttestMembers,
  approve_supplier_invoice,
  attest_viewer_of,
  decider_refusal,
  personal_attest_cap,
  reject_supplier_invoice,
  save_attest_policy,
)
from api.tests.banking.categorize_fakes import set_settings
from api.tests.banking.conftest import refuse
from api.tests.purchasing.attest_fakes import AttestCompany, Told, fail_reads, make_attest_company, recorded_decisions
from api.tests.purchasing.si_fakes import rows
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def books(session: AsyncSession, company: UUID, user: User, other_user: User) -> AttestCompany:
  return await make_attest_company(session, company, user, other_user)


@pytest.fixture
def order() -> list[str]:
  return []


@pytest.fixture
def told(monkeypatch: pytest.MonkeyPatch, order: list[str]) -> Any:
  with recorded_decisions(monkeypatch, order) as decisions:
    yield decisions


@pytest.fixture(autouse=True)
def events(monkeypatch: pytest.MonkeyPatch, order: list[str]) -> list[Any]:
  emitted: list[Any] = []

  async def emit(evt: Any, *_args: Any, **_kwargs: Any) -> None:
    emitted.append(evt)
    order.append("event")

  monkeypatch.setattr(event_bus, "emit", emit)
  return emitted


async def trail(session: AsyncSession, invoice: str) -> list[dict[str, Any]]:
  found = await rows(
    session,
    "SELECT user_id, decision, source, comment, limit_sek FROM supplier_invoice_attestations WHERE supplier_invoice_id = :i ORDER BY decided_at",
    i=invoice,
  )
  return [{**row, "user_id": str(row["user_id"])} for row in found]


async def open_links(session: AsyncSession, invoice: str) -> int:
  return (await rows(session, "SELECT count(*) AS n FROM supplier_invoice_attest_links WHERE supplier_invoice_id = :i AND consumed_at IS NULL", i=invoice))[0][
    "n"
  ]


def api_key(limit: int) -> CommitActor:
  return CommitActor(type="api_key", label="Agent", unattended_commit_limit=Decimal(limit))


class TestApproveSupplierInvoice:
  async def test_the_dashboard_attests_naming_the_signed_in_member(self, books: AttestCompany, session: AsyncSession, events: list[Any]) -> None:
    invoice = await books.invoice()
    outcome = await approve_supplier_invoice(books.ctx(books.cilla), invoice, source="app")
    assert outcome.ok
    assert outcome.data["approved"] is True
    assert outcome.data["invoice"]["status"] == "approved"
    assert outcome.data["attest"]["required"] is False
    assert [(row["user_id"], row["source"]) for row in await trail(session, invoice)] == [(books.cilla, "app")]
    assert [e.type for e in events] == ["supplier_invoice.approved"]

  async def test_a_service_door_names_the_attester_its_source_and_the_key_it_comes_through(self, books: AttestCompany, session: AsyncSession) -> None:
    await books.policy()
    await books.limit(books.anna, 20000)
    invoice = await books.invoice()
    outcome = await run_with_actor(api_key(15000), lambda: approve_supplier_invoice(books.ctx(books.anna), invoice, source="api"))
    assert outcome.ok
    # With levels on the key's ceiling caps the attest, and is what the trail keeps.
    assert [(r["user_id"], r["source"], r["limit_sek"]) for r in await trail(session, invoice)] == [(books.anna, "api", 15000)]

    over = await books.invoice()
    refused = await run_with_actor(api_key(5000), lambda: approve_supplier_invoice(books.ctx(books.anna), over, source="api"))
    assert (refused.ok, refused.code, refused.details) == (False, "UNATTENDED_COMMIT_LIMIT_EXCEEDED", {"attempted": 10000, "limit": 5000})
    assert await trail(session, over) == []

    link = await books.invoice()
    assert (await approve_supplier_invoice(books.ctx(books.anna), link, source="email_link")).ok
    assert [(r["source"], r["limit_sek"]) for r in await trail(session, link)] == [("email_link", 20000)]

  async def test_tells_the_registrant_once_the_attest_is_complete_unless_the_door_sends_one_mail_for_several(self, books: AttestCompany, told: Told) -> None:
    await books.policy()
    invoice = await books.invoice()
    await approve_supplier_invoice(books.ctx(books.anna), invoice, source="email_link")
    assert told == [(books.anna, invoice, "approved", None)]

    told.clear()
    decisions = AttestDecisionBatch()
    await approve_supplier_invoice(books.ctx(books.anna), await books.invoice(), source="email_link", decisions=decisions)
    assert (told, decisions.size) == ([], 1)

    # An approval that leaves the invoice waiting for the next attester tells nobody yet.
    await books.policy(mode="all")
    first = AttestDecisionBatch()
    assert (await approve_supplier_invoice(books.ctx(books.anna), await books.invoice(), source="email_link", decisions=first)).ok
    assert (await approve_supplier_invoice(books.ctx(books.anna), await books.invoice(), source="email_link")).ok
    assert (told, first.size) == ([], 0)

  async def test_sends_the_registrants_mail_after_the_event(self, books: AttestCompany, told: Told, order: list[str]) -> None:
    await books.policy()
    await approve_supplier_invoice(books.ctx(books.anna), await books.invoice(), source="email_link")
    assert order == ["event", "mail"]

  async def test_collects_the_answer_the_moment_the_attest_is_stored(self, books: AttestCompany, monkeypatch: pytest.MonkeyPatch) -> None:
    await books.policy()
    invoice = await books.invoice()
    real = attest_service.attest_supplier_invoice

    async def then_the_reads_fail(*args: Any) -> Any:
      answer = await real(*args)
      fail_reads(monkeypatch, attest_policy_read, "FROM company_attest_policies")
      return answer

    monkeypatch.setattr(attest_service, "attest_supplier_invoice", then_the_reads_fail)
    decisions = AttestDecisionBatch()
    with pytest.raises(DBAPIError):
      await approve_supplier_invoice(books.ctx(books.anna), invoice, source="mcp", decisions=decisions)
    assert decisions.size == 1

  async def test_answers_the_databases_refusals_in_the_doors_codes_and_emits_nothing(
    self, books: AttestCompany, events: list[Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await books.policy()
    invoice = await books.invoice()
    refusals: list[tuple[dict[str, Any], str, dict[str, Any] | None]] = [
      ({"ok": False, "code": "FORBIDDEN", "reason": "not_member"}, "FORBIDDEN", {"reason": "not_member"}),
      ({"ok": False, "code": "ATTEST_NOT_ALLOWED", "reason": "registrant"}, "ATTEST_NOT_ALLOWED", {"reason": "registrant"}),
      ({"ok": False, "code": "ATTEST_ALREADY_GIVEN"}, "ATTEST_ALREADY_GIVEN", None),
      (
        {"ok": False, "code": "ATTEST_LIMIT_EXCEEDED", "reason": "limit", "limit_sek": Decimal(10000), "amount_sek": Decimal(30000)},
        "ATTEST_LIMIT_EXCEEDED",
        {"reason": "limit", "limit_sek": 10000, "amount_sek": 30000},
      ),
      (
        {"ok": False, "code": "SI_APPROVE_NOT_REGISTERED", "current_status": "approved"},
        "SI_APPROVE_NOT_REGISTERED",
        {"current_status": "approved", "reason": "race"},
      ),
    ]
    for answer, code, details in refusals:

      async def refused(*_args: Any, answer: dict[str, Any] = answer) -> Any:
        return answer

      monkeypatch.setattr(attest_service, "attest_supplier_invoice", refused)
      outcome = await approve_supplier_invoice(books.ctx(books.anna), invoice, source="api")
      assert (outcome.ok, outcome.code) == (False, code)
      if details is not None:
        assert outcome.details == details
      if code == "FORBIDDEN":
        assert "bokföring" in (outcome.message_sv or "")
    assert events == []

  async def test_answers_si_not_found_and_si_approve_not_registered(self, books: AttestCompany, session: AsyncSession) -> None:
    missing = await approve_supplier_invoice(books.ctx(books.anna), str(uuid4()), source="api")
    assert (missing.ok, missing.code) == (False, "SI_NOT_FOUND")
    done = await books.invoice(status="approved", approved_at="2026-10-01T09:00:00Z")
    outcome = await approve_supplier_invoice(books.ctx(books.anna), done, source="api")
    assert (outcome.ok, outcome.code) == (False, "SI_APPROVE_NOT_REGISTERED")
    assert await trail(session, done) == []

  async def test_an_approval_that_does_not_complete_the_policy_says_who_is_left_and_emits_nothing(self, books: AttestCompany, events: list[Any]) -> None:
    await books.policy(mode="all")
    outcome = await approve_supplier_invoice(books.ctx(books.anna), await books.invoice(), source="api")
    assert outcome.ok
    assert outcome.data["approved"] is False
    attest = outcome.data["attest"]
    assert (attest["required"], attest["satisfied"], attest["remaining"], attest["approvals_needed"]) == (True, False, [books.bo], 1)
    assert events == []

  async def test_emits_the_event_of_a_stored_attest_even_when_the_invoice_cannot_be_read_back(
    self, books: AttestCompany, events: list[Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    invoice = await books.invoice()
    fail_reads(monkeypatch, attest_service, "SELECT * FROM supplier_invoices WHERE")
    outcome = await approve_supplier_invoice(books.ctx(books.cilla), invoice, source="api")
    assert outcome.ok
    current = outcome.data["invoice"]
    assert (current["id"], current["status"], current["approved_by"]) == (invoice, "approved", books.cilla)
    assert current["approved_at"]
    assert [e.type for e in events] == ["supplier_invoice.approved"]

  async def test_a_failed_call_answers_si_approve_update_failed(self, books: AttestCompany, session: AsyncSession) -> None:
    await books.policy()
    invoice = await books.invoice()
    async with refuse(session, "supplier_invoice_attestations", "INSERT"):
      outcome = await approve_supplier_invoice(books.ctx(books.anna), invoice, source="api")
    assert (outcome.ok, outcome.code) == (False, "SI_APPROVE_UPDATE_FAILED")

  async def test_a_dry_run_reads_the_rules_and_writes_nothing(self, books: AttestCompany, session: AsyncSession) -> None:
    await books.policy(mode="all")
    invoice = await books.invoice()
    outcome = await approve_supplier_invoice(books.ctx(books.anna), invoice, source="api", dry_run=True)
    assert outcome.ok
    assert outcome.dry_run
    preview = outcome.preview or {}
    assert preview["attest_required"] is True
    assert preview["completes_attest"] is False
    assert preview["attest_remaining_user_ids"] == [books.bo]
    assert (preview["status"], preview["attest_step"]) == ("registered", 1)
    assert await trail(session, invoice) == []

    # Anna attests up to 5 000 kr; the invoice is 10 000 kr and needs one attester.
    await books.policy()
    await books.limit(books.anna, 5000)
    capped = await approve_supplier_invoice(books.ctx(books.anna), invoice, source="api", dry_run=True)
    assert (capped.ok, capped.code, capped.details) == (False, "ATTEST_LIMIT_EXCEEDED", {"reason": "limit", "limit_sek": 5000, "amount_sek": 10000})

    outsider = await approve_supplier_invoice(books.ctx(str(uuid4())), invoice, source="api", dry_run=True)
    assert (outsider.ok, outsider.code) == (False, "FORBIDDEN")


class TestPersonalAttestCap:
  async def test_is_the_persons_limit_while_levels_govern_the_invoice_else_nothing(
    self, books: AttestCompany, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    invoice = await books.invoice()
    await books.policy()
    assert await personal_attest_cap(session, books.id, books.anna, invoice) is None
    await books.limit(books.anna, 5000)
    assert await personal_attest_cap(session, books.id, books.anna, invoice) == 5000
    assert await personal_attest_cap(session, books.id, books.bo, invoice) is None
    await books.policy(threshold_amount=50000)
    await books.limit(books.anna, 5000)
    assert await personal_attest_cap(session, books.id, books.anna, invoice) is None

    await books.policy()
    await books.limit(books.anna, 5000)
    fail_reads(monkeypatch, attest_policy_read, "FROM company_attest_limits")
    assert await personal_attest_cap(session, books.id, books.anna, invoice) is None


class TestRejectSupplierInvoice:
  async def test_records_the_rejection_with_its_comment_and_ends_the_round(self, books: AttestCompany, session: AsyncSession, told: Told) -> None:
    await books.policy(mode="all")
    invoice = await books.invoice()
    await approve_supplier_invoice(books.ctx(books.anna), invoice, source="app")
    await books.link(invoice, books.anna)
    await books.link(invoice, books.bo)
    outcome = await reject_supplier_invoice(books.ctx(books.bo), invoice, comment="  Fel belopp  ", source="app")
    assert outcome.ok
    assert outcome.data["status"] == "registered"
    assert UUID(outcome.data["attestation_id"])
    last = (await trail(session, invoice))[-1]
    assert (last["user_id"], last["decision"], last["comment"]) == (books.bo, "rejected", "Fel belopp")
    assert await open_links(session, invoice) == 0
    # The approvals given so far no longer count.
    again = await approve_supplier_invoice(books.ctx(books.anna), invoice, source="app")
    assert (again.ok, again.data["approved"], again.data["attest"]["remaining"]) == (True, False, [books.bo])

  async def test_keeps_the_first_1000_characters_of_a_comment(self, books: AttestCompany, session: AsyncSession, told: Told) -> None:
    await books.policy()
    invoice = await books.invoice()
    assert (await reject_supplier_invoice(books.ctx(books.bo), invoice, comment="x" * 1500, source="app")).ok
    assert len((await trail(session, invoice))[0]["comment"]) == 1000

  async def test_tells_the_registrant_with_the_comment_unless_the_door_sends_one_mail_for_several(self, books: AttestCompany, told: Told) -> None:
    await books.policy()
    invoice = await books.invoice()
    await reject_supplier_invoice(books.ctx(books.bo), invoice, comment="  Fel belopp  ", source="app")
    assert told == [(books.bo, invoice, "rejected", "Fel belopp")]

    told.clear()
    decisions = AttestDecisionBatch()
    await reject_supplier_invoice(books.ctx(books.bo), await books.invoice(), comment="Inte beställt", source="email_link", decisions=decisions)
    assert (told, decisions.size) == ([], 1)
    # Without a policy a rejection is no attest answer anyone waits on.
    await books.policy(enabled=False)
    none = AttestDecisionBatch()
    assert (await reject_supplier_invoice(books.ctx(books.bo), await books.invoice(), source="app", decisions=none)).ok
    assert (await reject_supplier_invoice(books.ctx(books.bo), await books.invoice(), source="app")).ok
    assert (told, none.size) == ([], 0)

  async def test_closes_the_links_before_the_mail_and_still_mails_when_closing_them_fails(
    self, books: AttestCompany, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await books.policy()
    invoice = await books.invoice()
    await books.link(invoice, books.anna)
    at_mail: list[int] = []
    mailed: list[str | None] = []

    async def notify(_session: Any, _company: Any, _attester: str, notices: Any) -> None:
      at_mail.append(await open_links(session, invoice))
      mailed.append(notices[0].comment)

    monkeypatch.setattr(attest_service, "notify_attest_decisions_safely", notify)
    await reject_supplier_invoice(books.ctx(books.bo), invoice, comment="Fel belopp", source="app")
    assert at_mail == [0]

    await books.link(invoice, books.anna)
    async with refuse(session, "supplier_invoice_attest_links"):
      with pytest.raises(DBAPIError):
        await reject_supplier_invoice(books.ctx(books.bo), invoice, source="app")
    assert mailed == ["Fel belopp", None]

  async def test_collects_a_stored_rejection_even_when_closing_its_links_fails_after_it(self, books: AttestCompany, session: AsyncSession) -> None:
    await books.policy()
    invoice = await books.invoice()
    await books.link(invoice, books.anna)
    decisions = AttestDecisionBatch()
    async with refuse(session, "supplier_invoice_attest_links"):
      with pytest.raises(DBAPIError):
        await reject_supplier_invoice(books.ctx(books.bo), invoice, source="email_link", decisions=decisions)
    assert decisions.size == 1

  async def test_refuses_an_invoice_that_does_not_wait_and_someone_the_policy_does_not_let_decide(self, books: AttestCompany) -> None:
    await books.policy()
    done = await books.invoice(status="approved", approved_at="2026-10-01T09:00:00Z")
    outcome = await reject_supplier_invoice(books.ctx(books.bo), done, source="app")
    assert (outcome.ok, outcome.code, outcome.details) == (False, "ATTEST_NOT_PENDING", {"current_status": "approved"})
    outsider = await reject_supplier_invoice(books.ctx(books.cilla), await books.invoice(), source="app")
    assert (outsider.ok, outsider.code) == (False, "ATTEST_NOT_ALLOWED")


class TestLoadAttestBlockedInvoiceIds:
  async def test_reads_no_invoice_when_the_policy_is_off(self, books: AttestCompany, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    fail_reads(monkeypatch, attest_policy_read, "FROM supplier_invoices")
    assert await load_attest_blocked_invoice_ids(session, books.id, [await books.invoice()]) == set()

  async def test_blocks_the_unattested_invoices_the_policy_requires_attest_for(self, books: AttestCompany, session: AsyncSession) -> None:
    await books.policy(threshold_amount=5000)
    big = await books.invoice(total=6000)
    small = await books.invoice(total=100)
    attested = await books.invoice(total=6000, approved_at="2026-10-01T09:00:00Z")
    assert await load_attest_blocked_invoice_ids(session, books.id, [big, small, attested]) == {big}

  async def test_raises_when_it_cannot_read_the_policy(self, books: AttestCompany, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    fail_reads(monkeypatch, attest_policy_read, "FROM company_attest_policies")
    with pytest.raises(DBAPIError):
      await load_attest_blocked_invoice_ids(session, books.id, [str(uuid4())])


class TestLoadCompanyAttestsSupplierInvoices:
  @pytest.mark.parametrize(
    ("method", "enabled", "attests"),
    [
      ("cash", True, False),
      ("cash", None, False),
      ("accrual", True, True),
      (None, True, True),
      ("accrual", False, False),
      ("accrual", None, False),
      (None, None, False),
    ],
  )
  async def test_attests_only_under_faktureringsmetoden_or_no_setting_with_the_policy_on(
    self, books: AttestCompany, session: AsyncSession, method: str | None, enabled: bool | None, attests: bool
  ) -> None:
    if enabled is not None:
      await books.policy(enabled=enabled)
    if method is None:
      await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": books.id})
    else:
      await set_settings(session, books.id, accounting_method=method)
    assert await load_company_attests_supplier_invoices(session, books.id) is attests

  @pytest.mark.parametrize("table", ["FROM company_settings", "FROM company_attest_policies"])
  async def test_a_failed_read_answers_true(self, books: AttestCompany, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, table: str) -> None:
    fail_reads(monkeypatch, attest_policy_read, table)
    assert await load_company_attests_supplier_invoices(session, books.id) is True


BASE = {"enabled": True, "threshold_amount": None, "mode": "any", "preparer_may_attest": False}


async def limits_of(session: AsyncSession, company: UUID) -> dict[str, Any]:
  found = await rows(session, "SELECT user_id, max_amount_sek FROM company_attest_limits WHERE company_id = :c", c=company)
  return {str(row["user_id"]): row["max_amount_sek"] for row in found}


class TestSaveAttestPolicy:
  async def test_needs_an_attester_when_on_and_refuses_someone_who_may_not_write(self, books: AttestCompany) -> None:
    none = await save_attest_policy(books.ctx(books.anna), {**BASE, "attesters": []})
    assert (none.ok, none.code) == (False, "ATTEST_POLICY_NO_ATTESTERS")
    stranger = str(uuid4())
    outsider = await save_attest_policy(books.ctx(books.anna), {**BASE, "attesters": [stranger]})
    assert (outsider.ok, outsider.code, outsider.details) == (False, "ATTEST_POLICY_ATTESTER_NOT_MEMBER", {"user_ids": [stranger]})
    unknown = await save_attest_policy(
      books.ctx(books.anna), {**BASE, "attesters": [books.anna], "project_attesters": [{"project": "P9", "attesters": [books.bo]}]}
    )
    assert (unknown.ok, unknown.code, unknown.details) == (False, "ATTEST_PROJECT_NOT_FOUND", {"projects": ["P9"]})

  async def test_needs_two_attesters_for_two_steps_and_gives_limits_only_to_attesters(self, books: AttestCompany, session: AsyncSession) -> None:
    two = await save_attest_policy(books.ctx(books.anna), {**BASE, "attesters": [books.anna], "two_step_from_sek": Decimal(50000)})
    assert (two.ok, two.code) == (False, "ATTEST_POLICY_TWO_STEP_NEEDS_TWO")
    limits = [{"user_id": books.cilla, "max_amount_sek": Decimal(1000)}]
    limit = await save_attest_policy(books.ctx(books.anna), {**BASE, "attesters": [books.anna], "limits": limits})
    assert (limit.ok, limit.code, limit.details) == (False, "ATTEST_LIMIT_NOT_ATTESTER", {"user_ids": [books.cilla]})
    assert await rows(session, "SELECT 1 FROM company_attest_policies WHERE company_id = :c", c=books.id) == []

  async def test_saves_the_policy_and_the_limits_with_who_changed_them_a_dry_run_writes_nothing(self, books: AttestCompany, session: AsyncSession) -> None:
    policy = {
      **BASE,
      "threshold_amount": Decimal(5000),
      "attesters": [books.anna, books.anna, books.bo],
      "two_step_from_sek": Decimal(50000),
      "limits": [{"user_id": books.anna, "max_amount_sek": Decimal("20000.004")}, {"user_id": books.bo, "max_amount_sek": None}],
    }
    dry = await save_attest_policy(books.ctx(books.anna), policy, dry_run=True)
    assert (dry.ok, dry.dry_run) == (True, True)
    assert (dry.preview or {})["limits"] == [{"user_id": books.anna, "max_amount_sek": 20000}, {"user_id": books.bo, "max_amount_sek": None}]
    assert await rows(session, "SELECT 1 FROM company_attest_policies WHERE company_id = :c", c=books.id) == []

    await books.sign_in(books.anna)
    saved = await save_attest_policy(books.ctx(books.anna), policy)
    assert saved.ok
    assert (saved.data["enabled"], saved.data["threshold_amount"], saved.data["two_step_from_sek"]) == (True, 5000, 50000)
    stored = (await rows(session, "SELECT attesters, updated_by, mode, preparer_may_attest FROM company_attest_policies WHERE company_id = :c", c=books.id))[0]
    assert [str(i) for i in stored["attesters"]] == [books.anna, books.bo]
    assert (str(stored["updated_by"]), stored["mode"], stored["preparer_may_attest"]) == (books.anna, "any", False)
    assert await limits_of(session, books.id) == {books.anna: 20000, books.bo: None}

    # Bo is no longer an attester: his limit goes with it, and the log names who removed it.
    assert (await save_attest_policy(books.ctx(books.anna), {**BASE, "attesters": [books.anna]})).code == "ATTEST_POLICY_TWO_STEP_NEEDS_TWO"
    assert (await save_attest_policy(books.ctx(books.anna), {**BASE, "attesters": [books.anna], "two_step_from_sek": None})).ok
    assert await limits_of(session, books.id) == {books.anna: 20000}
    log = await rows(session, "SELECT user_id FROM audit_log WHERE table_name = 'company_attest_limits' AND action = 'DELETE' AND company_id = :c", c=books.id)
    assert [str(row["user_id"]) for row in log] == [books.anna]

  async def test_leaves_what_the_caller_leaves_out_as_it_is(self, books: AttestCompany, session: AsyncSession) -> None:
    await books.policy(two_step_from_sek=80000, pre_attesters=[books.cilla])
    await books.limit(books.anna, 7000)
    await books.sign_in(books.anna)
    saved = await save_attest_policy(books.ctx(books.anna), {**BASE, "attesters": [books.anna, books.bo]})
    assert saved.ok
    policy = await load_attest_policy(session, books.id)
    assert (policy["two_step_from_sek"], policy["pre_attesters"]) == (80000, [books.cilla])
    assert await limits_of(session, books.id) == {books.anna: 7000}
    # Limits given replace them all.
    assert (await save_attest_policy(books.ctx(books.anna), {**BASE, "attesters": [books.anna, books.bo], "pre_attesters": [], "limits": []})).ok
    assert await limits_of(session, books.id) == {}
    assert (await load_attest_policy(session, books.id)).get("pre_attesters", []) == []

  async def test_answers_forbidden_to_a_session_that_is_no_owner_or_admin(self, books: AttestCompany, session: AsyncSession) -> None:
    await books.sign_in(books.bo)
    outcome = await save_attest_policy(books.ctx(books.bo), {**BASE, "attesters": [books.anna]})
    assert (outcome.ok, outcome.code) == (False, "FORBIDDEN")
    assert await rows(session, "SELECT 1 FROM company_attest_policies WHERE company_id = :c", c=books.id) == []


class TestAViewerThePolicyNames:
  async def test_approves_and_rejects_an_invoice_the_policy_asks_them_to_attest(self, books: AttestCompany) -> None:
    vera = await books.member("viewer")
    await books.policy([books.anna, vera])
    invoice = await books.invoice()
    approved = await approve_supplier_invoice(books.ctx(vera), invoice, source="app", dry_run=True)
    preview = approved.preview or {}
    assert (approved.ok, preview["attest_required"], preview["completes_attest"]) == (True, True, True)
    rejected = await reject_supplier_invoice(books.ctx(vera), invoice, source="app", dry_run=True)
    assert (rejected.ok, rejected.dry_run, (rejected.preview or {})["restarts_attest_round"]) == (True, True, True)

  async def test_is_refused_read_only_where_no_policy_governs_the_invoice(self, books: AttestCompany) -> None:
    vera = await books.member("viewer")
    await books.policy([books.anna, vera], enabled=False)
    invoice = await books.invoice()
    for decide in (approve_supplier_invoice, reject_supplier_invoice):
      refused = await decide(books.ctx(vera), invoice, source="app", dry_run=True)
      assert (refused.ok, refused.code, refused.details) == (False, "FORBIDDEN", {"reason": "read_only"})
    member = await approve_supplier_invoice(books.ctx(books.anna), invoice, source="app", dry_run=True)
    assert (member.ok, (member.preview or {})["attest_required"]) == (True, False)

  async def test_is_refused_as_no_attester_and_an_invoicer_never_attests(self, books: AttestCompany) -> None:
    vera, ivar = await books.member("viewer"), await books.member("invoicer")
    await books.policy([books.anna, books.bo, ivar])
    invoice = await books.invoice()
    for decide in (approve_supplier_invoice, reject_supplier_invoice):
      refused = await decide(books.ctx(vera), invoice, source="app", dry_run=True)
      assert (refused.ok, refused.code, refused.details) == (False, "ATTEST_NOT_ALLOWED", {"reason": "not_attester"})
    invoicer = await approve_supplier_invoice(books.ctx(ivar), invoice, source="app", dry_run=True)
    assert (invoicer.ok, invoicer.code, invoicer.details) == (False, "FORBIDDEN", {"reason": "not_member"})

  async def test_takes_a_viewer_as_an_attester_in_the_policy_not_an_invoicer(self, books: AttestCompany, session: AsyncSession) -> None:
    vera, ivar = await books.member("viewer"), await books.member("invoicer")
    refused = await save_attest_policy(books.ctx(books.anna), {**BASE, "attesters": [books.anna, ivar]})
    assert (refused.ok, refused.code, refused.details) == (False, "ATTEST_POLICY_ATTESTER_NOT_MEMBER", {"user_ids": [ivar]})
    assert await rows(session, "SELECT 1 FROM company_attest_policies WHERE company_id = :c", c=books.id) == []
    await books.sign_in(books.anna)
    assert (await save_attest_policy(books.ctx(books.anna), {**BASE, "attesters": [books.anna, vera]})).ok


class TestDeciderRefusalAndAttestViewerOf:
  members = AttestMembers(attesters=frozenset({"anna", "vera"}), writers=frozenset({"anna"}))
  invoice = {
    "user_id": "cilla",
    "currency": "SEK",
    "total": Decimal(5000),
    "total_sek": None,
    "exchange_rate": None,
    "status": "registered",
    "approved_at": None,
    "is_credit_note": False,
  }

  async def test_lets_someone_whose_attest_can_count_decide_and_only_bookkeepers_where_no_policy_governs(self) -> None:
    assert decider_refusal(self.members, "anna", unrestricted=True) is None
    assert decider_refusal(self.members, "vera", unrestricted=False) is None
    assert decider_refusal(self.members, "vera", unrestricted=True) == "read_only"
    assert decider_refusal(self.members, "stranger", unrestricted=False) == "not_member"

  async def test_offers_a_viewer_the_policy_names_both_decisions_and_none_where_no_policy_governs(self) -> None:
    governing = {**NO_ATTEST_POLICY, "enabled": True, "attesters": ["anna", "vera"]}
    both = {"may_approve": True, "may_reject": True, "reason": None}
    neither = {"may_approve": False, "may_reject": False, "reason": "read_only"}
    assert attest_viewer_of(governing, "accrual", self.invoice, [], "vera", self.members) == both
    assert attest_viewer_of(NO_ATTEST_POLICY, "accrual", self.invoice, [], "vera", self.members) == neither
    assert attest_viewer_of(NO_ATTEST_POLICY, "accrual", self.invoice, [], "anna", self.members) == both
