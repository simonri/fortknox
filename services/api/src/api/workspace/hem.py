"""Hem's server reads (the data half of src/app/(dashboard)/page.tsx, hem-sections.tsx and hem-first-thing-section.tsx).

Accounted's page was a server component: it awaited what the greeting shell and the redirects need, then streamed the
notice line, the setup checklist and the Att göra panes as three sections of their own. Here each is a read of its own,
so the web route draws the shell at once and fills each block as its answer lands:

  HemService.page        the redirect, or the shell's facts
  HemService.notices     the degraded-state notice line
  HemService.checklist   Kom igång's facts
  HemService.panes       the Att göra panes
  HemService.first_thing what a new company's Hem opens on instead, for a person in the rollout

What another module still has to port answers through `_until_ported`: a neutral value, and for the worklist None,
which the web shows as counts it could not read, never as "Allt är klart" (removed with the stubs, wave 7).
"""

import inspect
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import hem_inputs as agent_inputs
from api.agent import service as agent_service
from api.common.dates import today_iso_stockholm
from api.common.env_switches import is_company_questions_enabled
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.companies.landing import is_cockpit_landing_role
from api.integrations import skatteverket
from api.integrations.catalog import is_extension_enabled
from api.migration_providers.unfinished_connect import find_unfinished_connect
from api.onboarding import hem_inputs as onboarding_inputs
from api.reconciliation.db import plain_row
from api.workspace.hem_reads import HemReads
from api.workspace.repository import HemRepository

log = create_logger("hem")
question_log = create_logger("hem-question-first")

type HemView = Literal["hem", "borja"]

# Notice categories Hem leaves out of its notice slot. The Skatteverket reconnect has its own places (the Konton row
# and the Skattekonto page); a line about it over every visit to Att göra was noise. The bank switch and the expiring
# consent are Att göra rows, fed by the same computations as the notices, so saying it twice on one page is clutter.
HEM_NOTICE_SLOT_SKIPS: frozenset[str] = frozenset({"skv_disconnected", "bank_switch_needed", "bank_connection_expiring"})


async def _until_ported[T](default: T, read: Callable[[], Awaitable[T]] | Callable[[], T]) -> T:
  try:
    result = read()
    if inspect.isawaitable(result):
      return await result
    return result  # type: ignore[return-value]
  except PortStub as stub:
    log.info("hem: owner not ported yet", {"source": stub.source})
    return default


class HemService:
  """One request's Hem reads for one user in one company."""

  def __init__(self, session: AsyncSession, company_id: UUID, user_id: UUID, now: datetime) -> None:
    self._session = session
    self._company_id = company_id
    self._user_id = user_id
    self._now = now
    self._today = today_iso_stockholm(now)
    self._repository = HemRepository(session, company_id, user_id)
    self._reads = HemReads(session, company_id)

  async def page(self, *, company_picked: bool) -> dict[str, Any]:
    """`redirect` alone when Hem is not where the request ends, else the shell's facts. `company_picked`: the user chose
    this company this session (COMPANY_PICKED_COOKIE).

    Byrå owners and admins land in the cockpit, not in an auto-resolved client company; plain members land like regular
    users. The active company can be a fallback, so the session cookie is the explicit-choice signal: once they enter a
    client this session, "/" is that company's Hem again."""
    byra_roles = await self._repository.byra_roles()
    if not company_picked and any(is_cockpit_landing_role(role) for role in byra_roles):
      return {"redirect": "/byra"}

    settings, settings_error = await self._repository.setup_settings()
    active_tokens = await self._repository.skatteverket_connections(active_only=True)
    # Keyed on the user, not the company: the connection follows the person. A failed read raises.
    not_connected: onboarding_inputs.AiConnection = {"connected": False, "clients": []}
    ai_connection = await _until_ported(not_connected, lambda: onboarding_inputs.read_ai_connection(self._session, self._user_id))
    # The platform as ombud counts as connected too.
    ombud_read_access = await skatteverket.has_skatteverket_ombud_read_access(self._session, self._company_id)
    # A key only proves the sign-in. Until an agent has worked, Hem asks for a first task.
    first_task = await _until_ported(None, lambda: onboarding_inputs.read_first_task_client(self._session, self._user_id, ai_connection))

    # A FAILED settings read must not masquerade as "onboarding not done": that sent fully onboarded users back to the
    # wizard on a transient query failure.
    if settings_error is not None:
      raise RuntimeError(f"company_settings fetch failed: {settings_error}")

    gate = onboarding_inputs.decide_hem_gate(
      onboarding_complete=settings["onboarding_complete"] if settings else None, company_picked=company_picked, is_byra_member=len(byra_roles) > 0
    )
    if gate == "byra":
      return {"redirect": "/byra"}
    if gate == "onboarding" or settings is None:
      return {"redirect": "/onboarding"}

    return {
      "redirect": None,
      "initialSetup": {
        "path": settings["initial_setup_path"],
        "completedAt": settings["initial_setup_completed_at"],
        "dismissedAt": settings["initial_setup_dismissed_at"],
      },
      "setupOpen": not settings["initial_setup_completed_at"] and not settings["initial_setup_dismissed_at"],
      "vatRegistered": settings["vat_registered"],
      "momsPeriod": settings["moms_period"],
      "hasSkatteverketConnected": active_tokens > 0 or ombud_read_access,
      "aiConnection": ai_connection,
      "firstTaskClient": first_task,
      "firstThingEnabled": await _until_ported(False, lambda: onboarding_inputs.is_hem_first_thing_enabled(self._user_id)),
    }

  async def notices(self) -> list[dict[str, Any]]:
    """Broken or expiring bank connections, failing backups, the wrong-account hint: priority-ordered and
    dismissal-filtered."""
    empty: list[dict[str, Any]] = []
    found = await _until_ported(empty, lambda: agent_inputs.get_company_notices(self._session, self._company_id, user_id=self._user_id, now=self._now))
    return [notice for notice in found if notice["category"] not in HEM_NOTICE_SLOT_SKIPS]

  async def checklist(self) -> dict[str, Any]:
    """What Kom igång's steps read. The momsdeklaration line is worded on the web from `nextVatDueDate`."""
    connections, _ = await self._reads.active_bank_connections()
    transaction_count, _ = await self._reads.transaction_count()
    sie_imports, _ = await self._reads.completed_sie_import_count()
    # Any item ever received in the document inbox marks the receipts step done, and so does a document a person put in
    # another way (photo or upload onto a transaction, mail, WhatsApp).
    inbox_items, _ = await self._reads.inbox_item_count()
    has_receipts = (inbox_items or 0) > 0 or await self._repository.has_document_from(onboarding_inputs.RECEIPT_UPLOAD_SOURCES)
    # The connection's own count, any status: a lapsed one is still a connection made.
    connected = await self._repository.skatteverket_connections(active_only=False) > 0
    unfinished = None
    if is_extension_enabled("arcim-migration"):
      # A provider connect that stalled before the token: the books step offers to retry it or upload a SIE file.
      unfinished = await find_unfinished_connect(self._session, str(self._company_id), self._now)
    appointment = await skatteverket.get_skatteverket_ombud_appointment(self._session, self._company_id)
    return {
      "hasCustomers": await self._repository.customer_count() > 0,
      "hasInvoices": await self._repository.invoice_count() > 0,
      "hasBankConnected": onboarding_inputs.has_bank_feed(active_bank_connections=len(connections or []), transaction_count=transaction_count or 0),
      "hasSIEImport": (sie_imports or 0) > 0,
      "hasSkatteverketConnected": connected or await skatteverket.has_skatteverket_ombud_read_access(self._session, self._company_id),
      "hasInboxItems": has_receipts,
      "nextVatDueDate": await self._repository.next_vat_due_date(self._today),
      "skippedSteps": onboarding_inputs.skipped_setup_steps(await self._repository.ui_state(), self._company_id),
      "skvOmbudEnabled": await skatteverket.is_skatteverket_ombud_enabled(),
      # Appointed but not yet in Skatteverket's register: the step says it waits.
      "skvOmbudWaiting": appointment["state"] == "waiting",
      "unfinishedConnect": {"provider": unfinished["provider"]} if unfinished else None,
      "sieSweep": latest_sweep([*(c.last_sie_sweep for c in connections or []), await self._repository.latest_file_sweep()]),
    }

  async def panes(self, *, view: HemView, setup_open: bool, skatteverket_connected: bool) -> dict[str, Any]:
    """The Att göra panes. Each list is read once and its count comes from the same read, so the two never disagree."""
    session, company_id, user_id, now = self._session, self._company_id, self._user_id, self._now
    none: list[dict[str, Any]] = []
    no_underlag: dict[str, Any] = {"total": 0, "sampled": 0, "top": None}

    # At the scan cap: the worklist count is the list's length.
    suggested_matches = await _until_ported(none, lambda: agent_inputs.list_suggested_matches(session, company_id, agent_inputs.SUGGESTED_MATCH_SCAN_CAP))
    expense_payouts = await _until_ported(none, lambda: agent_inputs.list_expense_payouts_due(session, company_id))
    skattekonto_payment = await _until_ported(None, lambda: agent_service.list_skattekonto_payment_due(session, company_id, self._today))
    missing_underlag = await _until_ported(no_underlag, lambda: agent_inputs.list_missing_underlag_sample(session, company_id))
    bank_switches = await _until_ported(none, lambda: agent_inputs.list_bank_switch_due(session, company_id, now))
    payments_verification = await _until_ported(None, lambda: agent_inputs.list_payments_verification_due(session, company_id, now))
    attests_due = await _until_ported(none, lambda: agent_inputs.list_supplier_invoice_attests_due(session, company_id, user_id))
    documents_to_sign = await _until_ported(none, lambda: agent_inputs.list_documents_to_sign(session, company_id, user_id, now))
    payee_changes = await _until_ported(none, lambda: agent_inputs.list_supplier_payee_changes_due(session, company_id))
    payments_failed = await _until_ported(none, lambda: agent_inputs.list_payments_failed_due(session, company_id))
    # Without the invoices the failed-payment rows already show.
    attested_to_pay = await _until_ported(None, lambda: agent_inputs.list_attested_to_pay_due(session, company_id, payments_failed=payments_failed))
    payments_to_sign = await _until_ported(None, lambda: agent_inputs.list_payments_to_sign_due(session, company_id))
    suggestions = await _until_ported(none, lambda: agent_service.list_open_suggestions(session, company_id))
    grant_review = await _until_ported(None, lambda: agent_service.load_grant_review(session, company_id, with_agents=True))
    # The same source as the sidebar badges, so the numbers can never diverge.
    worklist = await _until_ported(
      None,
      lambda: agent_inputs.get_worklist_counts(
        session,
        company_id,
        suggested_matches=suggested_matches,
        expense_payouts_due=expense_payouts,
        skattekonto_payment_due=skattekonto_payment,
        missing_underlag=missing_underlag,
        bank_switch_due=bank_switches,
        payments_verification_due=payments_verification,
        supplier_payee_changes_due=payee_changes,
        payments_failed_due=payments_failed,
        open_suggestions=suggestions,
        documents_to_sign=documents_to_sign,
        attested_to_pay_due=attested_to_pay,
        payments_to_sign_due=payments_to_sign,
      ),
    )
    resume_items = await _until_ported(none, lambda: agent_inputs.list_resume_items(session, company_id, now))
    open_questions = await _until_ported(0, lambda: agent_inputs.count_open_questions(session, company_id))

    connections, connections_error = await self._reads.active_bank_connections()
    # A failed read must NOT tell a connected company that no bank is connected: errors read as connected.
    has_active_connection = connections_error is not None or len(connections or []) > 0
    empty_ledger, no_bank_feed = await self._ledger_and_feed(setup_open, has_active_connection)

    # The Skatteverket chip only shows for a company that is not connected, and says it waits while the register has not
    # listed its grant.
    ombud_enabled = await skatteverket.is_skatteverket_ombud_enabled()
    ombud_waiting = (
      ombud_enabled
      and not setup_open
      and not skatteverket_connected
      and (await skatteverket.get_skatteverket_ombud_appointment(session, company_id))["state"] == "waiting"
    )
    return {
      "todayIso": self._today,
      "worklist": worklist,
      "expensePayouts": expense_payouts,
      "attestsDue": attests_due,
      "documentsToSign": documents_to_sign,
      "skattekontoPayment": skattekonto_payment,
      "attestedToPay": attested_to_pay,
      "paymentsToSign": payments_to_sign,
      "missingUnderlag": missing_underlag,
      "bankSwitches": bank_switches,
      "paymentsVerification": payments_verification,
      "supplierPayeeChanges": payee_changes,
      "paymentsFailed": payments_failed,
      # The several-invoice payments get rows of their own.
      "invoiceSets": [m for m in suggested_matches if m.get("allocations")],
      "suggestions": suggestions,
      "openQuestions": open_questions,
      "grantReview": grant_review,
      "resumeItems": resume_items,
      # The rows of the Bevaka consent row, whose day-math is the web's expiringBankConnectionsFrom.
      "bankConnections": [plain_row(c._mapping) for c in connections or []],
      "emptyLedger": empty_ledger,
      "noBankFeed": no_bank_feed,
      "hasActiveBankConnection": has_active_connection,
      "skvOmbudEnabled": ombud_enabled,
      "skvOmbudWaiting": ombud_waiting,
      # Hem's glance line, on that view alone.
      "nextDeadline": await self._repository.next_deadline(self._today) if view == "hem" else None,
    }

  async def first_thing(self, *, ai_client_connected: bool) -> dict[str, Any]:
    """Hem for a person in the first-thing rollout: a new company opens on one named first thing (`view` first_thing),
    after the open questions when the company has the question list (questions). Every other case, and a person who
    closed the block, is the usual Hem (hem). So is a read-only member, the demo company, a company with a deadline that
    needs attention, and a company created before the day the block applies from (HEM_FIRST_THING_FROM). The company's
    age, the closed block, the role and that day are checked before the worklist is read."""
    usual: dict[str, Any] = {"view": "hem"}
    session, company_id = self._session, self._company_id
    if not await _until_ported(False, lambda: onboarding_inputs.is_hem_first_thing_enabled(self._user_id)):
      return usual
    membership = await self._repository.membership() or {}
    created_at = membership.get("created_at")
    # An older company gets the usual Hem before anything is read for the block.
    if not onboarding_inputs.is_new_company(created_at, self._today):
      return usual

    ui_state = await self._repository.ui_state()
    closed = bool(_of_company(ui_state, "first_thing_closed", company_id))

    if is_company_questions_enabled(str(company_id)):
      questions: list[dict[str, Any]] = []
      try:
        async with session.begin_nested():
          asked = await agent_inputs.list_app_questions(session, company_id)
        questions = onboarding_inputs.walk_questions(asked, _of_company(ui_state, "hem_questions_passed", company_id))
      except Exception as error:
        # A failed read falls through as if there were no questions.
        question_log.warn("the open questions could not be read", {"companyId": str(company_id), "error": str(error)})
      if questions:
        return {"view": "questions", "questions": questions}

    # The closed block hides the first thing, never a question filed after the person last went through them.
    if closed:
      return usual
    # None of the first things is a read-only member's to do.
    role = membership.get("role")
    can_write = role is not None and role != "viewer"
    if not can_write:
      return usual
    # The demo company a visitor tries the app in shows the usual Hem.
    demo_company = membership["is_sandbox"] is True
    if demo_company:
      return usual
    created_from = onboarding_inputs.hem_first_thing_created_from()
    if created_from and not onboarding_inputs.created_on_or_after(created_at, created_from):
      return usual

    worklist = await _until_ported(None, lambda: agent_inputs.get_worklist_counts(session, company_id))
    connections, connections_error = await self._reads.active_bank_connections()
    transactions, transactions_error = await self._reads.transaction_count()
    sie_imports, sie_imports_error = await self._reads.completed_sie_import_count()
    # An answer given a moment ago: the block says it is being gone through and reads itself again.
    since = self._now - timedelta(milliseconds=onboarding_inputs.ANSWER_PICKUP_WINDOW_MS)
    reading_answers = await _until_ported(False, lambda: agent_inputs.has_answer_since(session, company_id, since))
    # A failed read shows the usual Hem: guessing "nothing connected" would send a connected company to the bank step.
    if worklist is None or connections_error or transactions_error or sie_imports_error:
      return usual

    transaction_count = transactions or 0
    first_thing = onboarding_inputs.pick_first_thing(
      in_rollout=True,
      counts=worklist["counts"],
      has_bank_feed=onboarding_inputs.has_bank_feed(active_bank_connections=len(connections or []), transaction_count=transaction_count),
      has_imported_books=(sie_imports or 0) > 0,
      has_transactions=transaction_count > 0,
      company_created_at=created_at,
      today=self._today,
      closed=closed,
      can_write=can_write,
      demo_company=demo_company,
      # The bank connection is an extension: without it the bank rows come in as a statement file.
      bank_connect_offered=is_extension_enabled("enable-banking"),
      created_from=created_from,
    )
    if not first_thing:
      return usual

    # The chat a hand-off opens gets a prompt that names no company, and a connection starts such a task in its own
    # company: only the clients whose connection belongs to this company are offered here.
    no_clients: list[str] = []
    clients = (
      await _until_ported(no_clients, lambda: onboarding_inputs.load_ai_clients_bound_to(session, self._user_id, company_id))
      if ai_client_connected
      else no_clients
    )
    return {
      "view": "first_thing",
      "kind": first_thing["kind"],
      "lead": first_thing["lead"],
      "after": first_thing["after"],
      "clients": clients,
      "inboxHref": worklist.get("inboxHref"),
      "proposals": worklist["counts"].get("pending_operations") or 0,
      "readingAnswers": reading_answers,
    }

  async def _ledger_and_feed(self, setup_open: bool, has_active_connection: bool) -> tuple[bool, bool]:
    """(empty_ledger, no_bank_feed). "Empty ledger" only matters while the setup checklist is open. Once it is closed,
    an empty list on an empty ledger with no bank row on its way is not "all done". Each is read only in the state it
    matters in, and a failed read keeps the ordinary copy: it must never tell a company with real bookkeeping that its
    ledger is blank."""
    if not setup_open and has_active_connection:
      return False, False
    posted, error = await self._repository.first_posted_entry()
    empty = error is None and posted is None
    if setup_open or not empty:
      return setup_open and empty, False
    transaction_count, count_error = await self._reads.transaction_count()
    has_feed = onboarding_inputs.has_bank_feed(active_bank_connections=0, transaction_count=transaction_count or 0)
    return False, count_error is None and not has_feed


def _of_company(ui_state: Any, key: str, company_id: UUID) -> Any:
  """`ui_state?.[key]?.[companyId]`."""
  by_company = ui_state.get(key) if isinstance(ui_state, Mapping) else None
  return by_company.get(str(company_id)) if isinstance(by_company, Mapping) else None


def latest_sweep(candidates: list[Any]) -> dict[str, Any] | None:
  """The latest SIE sweep's outcome, for the checklist's bank step ("X matchade, Y att granska"); a tie keeps the
  earlier candidate."""
  sweeps = [c for c in candidates if isinstance(c, Mapping)]
  if not sweeps:
    return None
  latest = sweeps[0]
  for sweep in sweeps[1:]:
    if (sweep.get("ran_at") or "") > (latest.get("ran_at") or ""):
      latest = sweep
  return {key: latest.get(key) or 0 for key in ("auto_linked", "suggested", "unmatched", "errors")}
