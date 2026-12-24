"""Status sync for payments the bank has not finished with, the payment status cron (port of src/lib/payments/orders/sync.ts, with the
sweep_stale_payment_order_claims RPC).

Open Payments has no webhooks for payments, so polling is the truth: every order the bank holds and that is not final is read and moved
forward (accepted to executed, a second signer done, a rejection).

First, claims nobody finished (sweep_stale_payment_order_claims): a create whose write-ahead marker is older than STALE_CREATE_MINUTES
never got the bank's answer, so nobody knows what the bank holds; it is marked outcome unknown (the payment_orders migration, rule 1) and
stays in payment until its debit or a person resolves it. A claimed order whose create never started was never sent and is released. That
pass needs no provider and always runs; everything after it reads a bank, so an installation without a payments provider stops there.

An unsigned payment whose invoice no longer needs paying (paid another way, credited) is cancelled at the bank, once: a confirmed cancel
cancels the order, any other answer holds it for a person (order_release).

Last, the debit sweeps (order_debit_sweeps).

Every run, bank or not, clears the signer's IP address of each signing none of whose orders is at the bank any more
(_forget_ips_of_closed_signings): it is personal data kept only for the reads and cancels above.

Bounded three ways, because every read is a call to a bank that may take 30 s to fail. The run asks its budget (api.common.run_budget)
before each bank read and leaves the rest for the next run, oldest answer first, so it is never killed mid-run with the mails and sweeps
after it undone. The banks take turns (order_sync_banks.reading_order), and one whose read goes unanswered goes last: asked again only
once every other bank's payments are read, so a bank that is down, or a payment whose read always fails, costs the others one timeout, and
that bank's other payments are still reached while time is left. Abandoned signings are worked in the first half of the budget and by the
same rule. The two debit sweeps make no bank call and have a budget of their own. And a payment planned for a later day is read every few
hours, not every run (is_due_for_status_read).

Accounted's writes were autocommitted: here each is committed before the next bank call (keep_written), so no transaction and no row lock
waits for a bank, and what the bank did is never rolled back by a later failure in the run.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.resource_psu import StoredBatchSigner, stored_batch_signer
from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.run_budget import UNLIMITED_RUN, RunBudget
from api.companies.org_number import company_org_number
from api.supplier_invoices.rpc_common import RpcRaise
from api.transactions.bank_feed_cron import SessionFactory
from api.transactions.payments import initiation_provider
from api.transactions.payments.initiation_provider import (
  PAYMENT_NOT_FOUND,
  PaymentInitiationProvider,
  PaymentPartyContext,
  PaymentProviderError,
  SigningProgress,
)
from api.transactions.payments.order_apply_state import apply_provider_state
from api.transactions.payments.order_debit_sweeps import link_orders_without_invoice_by_debit, logged_error, settle_executed_orders_by_debit
from api.transactions.payments.order_debtor import payment_account_context
from api.transactions.payments.order_events import log_payment_order_events
from api.transactions.payments.order_release import (
  ReleaseActor,
  cancel_for_closed_invoice,
  end_failed_signing,
  keep_written,
  release_payment_order,
  unpayable_orders,
  write_quietly,
)
from api.transactions.payments.order_status import (
  BANK_HELD_PAYMENT_ORDER_STATUSES,
  SCHEDULED_PAYMENT_AHEAD_DAYS,
  SCHEDULED_PAYMENT_READ_EVERY_MS,
  UNANSWERED_SIGNING_MINUTES,
  PaymentOrderStatus,
)
from api.transactions.payments.order_sync_banks import BankHealth, reading_order
from api.transactions.payments.order_types import PaymentOrderBatchStatus, provider_product, signing_target_of

STALE_CREATE_MINUTES = 15
"""How long a create may run before it counts as dead: well past the signing routes' limit (300 s), so a live create is never swept. The
sweep refuses anything under ten minutes."""
ABANDONED_SIGNING_MINUTES = 15
"""A BankID signing nobody finished: BankID itself gives up after a few minutes."""
SIGNING_PASS_RESERVE_MS = 90_000
"""Abandoned signings are started only while this much of the read budget is left: a signing is several bank calls and cannot be picked up
half way, so a large or slow one must not take the time of every payment read after it."""
CANCEL_FOLLOW_DAYS = 7
"""A planned payment someone asked the bank to cancel this recently is read on every run (_cancel_asked_recently)."""
_BATCH_LIMIT = 200
_IP_SWEEP_LIMIT = 200
"""The signings whose kept IP address the sweep looks at per run."""

# Statuses only a finished signing reaches.
_SIGNED: frozenset[PaymentOrderStatus] = frozenset({"awaiting_second_signer", "accepted", "executed"})
_CLOSED: frozenset[PaymentOrderStatus] = frozenset({"rejected", "cancelled", "failed"})

type _Row = dict[str, Any]


# ── the sweep_stale_payment_order_claims RPC ────────────────────────────────────────────────────────────────────


async def sweep_stale_payment_order_claims(session: AsyncSession, before: datetime) -> dict[str, int]:
  """The `sweep_stale_payment_order_claims(p_before)` RPC: `{marked_unknown, released}`. Refuses a `before` closer than ten minutes
  back."""
  async with session.begin_nested():
    if await session.scalar(text("SELECT CAST(:before AS timestamptz) > now() - interval '10 minutes'"), {"before": before}):
      raise RpcRaise("sweep_stale_payment_order_claims: p_before must lie at least 10 minutes back", "22023")
    stale = (
      await session.execute(
        text("""
          SELECT id, batch_id, supplier_invoice_id FROM payment_orders
           WHERE status = 'submitted' AND provider_payment_id IS NULL AND outcome_unknown_at IS NULL
             AND (create_started_at < :before OR (create_started_at IS NULL AND submitted_at < :before))
        """),
        {"before": before},
      )
    ).all()
    if not stale:
      return {"marked_unknown": 0, "released": 0}
    ids = [order.id for order in stale]

    # Invoices, then orders (the claim's lock order).
    invoice_ids = [order.supplier_invoice_id for order in stale if order.supplier_invoice_id]
    await session.execute(text("SELECT id FROM supplier_invoices WHERE id = ANY(:ids) ORDER BY id FOR UPDATE"), {"ids": invoice_ids})
    await session.execute(text("SELECT id FROM payment_orders WHERE id = ANY(:ids) ORDER BY id FOR UPDATE"), {"ids": ids})

    marked = await session.scalar(
      text("""
        WITH marked AS (
          UPDATE payment_orders SET outcome_unknown_at = now(), create_started_at = NULL, provider_error_code = 'CREATE_NOT_FINISHED'
           WHERE id = ANY(:ids) AND status = 'submitted' AND provider_payment_id IS NULL AND outcome_unknown_at IS NULL
             AND create_started_at < :before
          RETURNING id, company_id, batch_id
        ), logged AS (
          INSERT INTO payment_order_events (company_id, payment_order_id, batch_id, event_type, detail)
          SELECT company_id, id, batch_id, 'outcome_unknown', jsonb_build_object('code', 'CREATE_NOT_FINISHED', 'source', 'status_sync')
            FROM marked
          RETURNING 1
        )
        SELECT count(*) FROM logged
      """),
      {"ids": ids, "before": before},
    )

    never_started = (
      await session.execute(
        text("""
          SELECT id, company_id, batch_id FROM payment_orders
           WHERE id = ANY(:ids) AND status = 'submitted' AND provider_payment_id IS NULL AND outcome_unknown_at IS NULL
             AND create_started_at IS NULL AND submitted_at < :before
           ORDER BY id
        """),
        {"ids": ids, "before": before},
      )
    ).all()
    released = 0
    for order in never_started:
      answer = await release_payment_order(session, order.company_id, order.id, order.batch_id, None, None, "CREATE_NEVER_STARTED")
      released += answer["ok"]

    # A signing left without any order ends.
    await session.execute(
      text("""
        UPDATE payment_order_batches b SET status = 'failed'
         WHERE b.id = ANY(:ids) AND b.status = 'created' AND NOT EXISTS (SELECT 1 FROM payment_orders po WHERE po.batch_id = b.id)
      """),
      {"ids": list({order.batch_id for order in stale if order.batch_id})},
    )
    return {"marked_unknown": marked or 0, "released": released}


# ── one run ─────────────────────────────────────────────────────────────────────────────────────────────────────


def _new_result() -> dict[str, Any]:
  return {
    "checked": 0,
    "moved": 0,
    # Creates older than STALE_CREATE_MINUTES that never got the bank's answer, now marked outcome unknown.
    "markedUnknown": 0,
    # Claims whose create never started: released (or cancelled when their invoice closed).
    "released": 0,
    # Signings nobody finished: when the bank reports their BankID failed, their payments cancelled at the bank and the orders back to
    # approved; when it still had not UNANSWERED_SIGNING_MINUTES on, the orders back to 'submitted'.
    "abandoned": 0,
    # Signings finished at the bank after the dialog closed: the batch now says so.
    "signedLate": 0,
    # Unsigned payments cancelled at the bank because their invoice no longer needs paying.
    "cancelledForClosedInvoice": 0,
    # Such payments whose cancel the bank did not confirm: held for a person.
    "heldForPerson": 0,
    # Executed orders settled by a debit already in the feed.
    "settledByDebit": 0,
    # Orders without an invoice (skattekonto, salary) linked to their debit in the feed and executed.
    "linkedByDebit": 0,
    # Signings none of whose orders is at the bank any more whose signer's IP address was cleared.
    "forgottenIps": 0,
    # Orders and signings the run's budget left for the next run: not asked, nothing lost.
    "deferred": 0,
    # Banks that left UNANSWERED_READS_PER_BANK reads in a row unanswered in this run: their payments were asked about last.
    "banksNotAnswering": 0,
    "errors": 0,
  }


@dataclass(slots=True)
class _Run:
  """What the passes of one run share: the counts, and what bounds and speeds up its bank reads."""

  session: AsyncSession
  log: Any
  budget: RunBudget
  result: dict[str, Any] = field(default_factory=_new_result)
  banks: BankHealth = field(default_factory=BankHealth)
  org_numbers: dict[UUID, str | None] = field(default_factory=dict)
  signers: dict[UUID, StoredBatchSigner] = field(default_factory=dict)

  async def bank_of(self, company_id: UUID) -> tuple[PaymentInitiationProvider, str] | None:
    """The provider that reaches the company's banks and the number it knows the company by; None when nobody can ask."""
    provider = await initiation_provider.get_payment_initiation_provider(company_id)
    if provider is None:
      return None
    if company_id not in self.org_numbers:
      self.org_numbers[company_id] = await company_org_number(self.session, company_id)
    org_number = self.org_numbers[company_id]
    return (provider, org_number) if org_number else None

  async def party(self, order: Mapping[str, Any], org_number: str) -> PaymentPartyContext:
    """statusParty: reading a payment's status (or cancelling it) unattended: the company, the debtor bank, the PSU-ID the payment was
    created with (several banks require the same one on every later call to it) and the IP address the signing was started from
    (Länsförsäkringar and SEB refuse a status read without a PSU-IP-Address), both from payment_batch_psus, read once per signing and
    run; None when none is kept, never a guessed or a server address. No person is present, so no user agent."""
    batch_id = order["batch_id"]
    signer = StoredBatchSigner(None, None)
    if batch_id:
      if batch_id not in self.signers:
        self.signers[batch_id] = await stored_batch_signer(self.session, batch_id)
      signer = self.signers[batch_id]
    debtor = order["debtor_snapshot"]
    return {
      "companyId": order["company_id"],
      "companyOrgNumber": org_number,
      "accountContext": payment_account_context(debtor.get("psu_type")),
      "debtorBic": debtor["bic"],
      "affiliatedAspspId": debtor.get("affiliated_aspsp_id"),
      "signerPersonalNumber": signer.psu_id,
      "psuIpAddress": signer.ip_address,
      "psuUserAgent": None,
    }

  async def read_status(self, provider: PaymentInitiationProvider, party: PaymentPartyContext, order: Mapping[str, Any]) -> PaymentOrderStatus:
    """One payment asked about at its bank and its order moved to the answer. Raises the read's failure, counted and logged."""
    self.result["checked"] += 1
    await keep_written(self.session)
    try:
      state = await provider.get_payment_state(party, order["provider_payment_id"], provider_product(order))
      self.banks.answered(order)
      status = await apply_provider_state(self.session, order, state, None, self.log)
    except Exception as error:
      self.result["errors"] += 1
      self.log.warning("payment status sync failed for one order", orderId=str(order["id"]), code=_error_code(error))
      if _is_unanswered_read(error):
        self.banks.unanswered(order)
      elif isinstance(error, PaymentProviderError):
        self.banks.answered(order)
      raise
    await keep_written(self.session)
    if status != order["status"]:
      self.result["moved"] += 1
    return status


async def sync_payment_order_statuses(
  sessions: SessionFactory, log: Any, budget: RunBudget = UNLIMITED_RUN, sweep_budget: RunBudget | None = None
) -> dict[str, Any]:
  """syncPaymentOrderStatuses: the PaymentStatusSyncResult counts (_new_result), with `noProvider` True when no payments provider is
  registered and only the stale-claim and IP passes ran. `sweep_budget` is for the two debit sweeps, which call no bank and may run past
  the reads' budget; without one they share it."""
  async with sessions() as session:
    run = _Run(session, log, budget)
    result = run.result
    try:
      counts = await sweep_stale_payment_order_claims(session, _minutes_ago(STALE_CREATE_MINUTES))
      result["markedUnknown"], result["released"] = counts["marked_unknown"], counts["released"]
    except Exception as error:
      result["errors"] += 1
      log.error("stale payment order claims could not be swept", error=logged_error(error))  # noqa: TRY400 - as the TS log.error
    await keep_written(session)

    # Dark installation: nothing below can be done without asking a bank.
    if not await initiation_provider.has_payment_initiation_providers():
      await _forget_ips_of_closed_signings(run)
      return {**result, "noProvider": True}

    await _settle_abandoned_signings(run)
    await _read_payments_at_the_bank(run)
    result["banksNotAnswering"] = run.banks.not_answering
    await settle_executed_orders_by_debit(session, log, result, sweep_budget or budget)
    await link_orders_without_invoice_by_debit(session, log, result, sweep_budget or budget)
    await _forget_ips_of_closed_signings(run)
    if result["deferred"] > 0 or result["banksNotAnswering"] > 0:
      log.warning("payment status sync left payments for the next run", deferred=result["deferred"], banksNotAnswering=result["banksNotAnswering"])
    return result


def _minutes_ago(minutes: int) -> datetime:
  return datetime.now(UTC) - timedelta(minutes=minutes)


def _error_code(error: Exception) -> str:
  return error.code if isinstance(error, PaymentProviderError) else "UNEXPECTED_ERROR"


def _is_refused_read(error: Exception) -> bool:
  """A read the bank refused outright rather than one that failed on the way: Connect answers 422 for the bank's refusal and the port says
  PAYMENT_NOT_FOUND for a payment the bank does not know. Asked the same way, it is refused on every run. SEB and Länsförsäkringar refuse
  a status read without a PSU-IP-Address ("PSU-IP-Address is mandatory for payment", "Invalid PSU-IP-Address"), and no address is kept for
  a signing started before payment_batch_psus.psu_ip_address existed. An unreachable service, a 5xx, a throttle or a lost answer is not a
  refusal: the next run asks again."""
  return (
    isinstance(error, PaymentProviderError)
    and not error.retryable
    and not error.outcome_unknown
    and (error.http_status == 422 or error.code == PAYMENT_NOT_FOUND)
  )


def _is_unanswered_read(error: Exception) -> bool:
  """A read the bank (or the service in front of it) never answered: unreachable, a 5xx, a throttle, a timeout. The provider calls those
  retryable; a refusal is an answer."""
  return isinstance(error, PaymentProviderError) and error.retryable


# ── the payments at the bank ────────────────────────────────────────────────────────────────────────────────────


def is_due_for_status_read(order: Mapping[str, Any], now: datetime | None = None, cancel_asked: bool = False) -> bool:
  """isDueForStatusRead: whether a payment at the bank is asked about in this run. One planned for a later day (accepted, more than
  SCHEDULED_PAYMENT_AHEAD_DAYS ahead on the Swedish calendar) only when its last answer is SCHEDULED_PAYMENT_READ_EVERY_MS old; every
  other one, and one never answered about, on every run. So is a planned payment someone asked the bank to cancel (`cancel_asked`): the
  bank may want the cancel signed in the online bank, and the person who did that is waiting to see it here (crm#1699)."""
  if order["status"] != "accepted" or cancel_asked:
    return True
  now = now or datetime.now(UTC)
  if str(order["requested_execution_date"]) <= add_days_iso(today_iso_stockholm(now), SCHEDULED_PAYMENT_AHEAD_DAYS):
    return True
  answered: datetime | None = order["provider_status_at"]
  return answered is None or now - answered >= timedelta(milliseconds=SCHEDULED_PAYMENT_READ_EVERY_MS)


async def _read_payments_at_the_bank(run: _Run) -> None:
  """Every payment at the bank, oldest answer first, then the ones due a read (is_due_for_status_read), at most _BATCH_LIMIT of them. What a
  run does not reach keeps the oldest answer and is first in the next. The rule is applied here and not in the query, so it has one
  definition: the rows it leaves out are read from the database, which is cheap, and not from the bank, which is what the run's time goes
  to."""
  session, result = run.session, run.result
  now = datetime.now(UTC)
  at_the_bank = _dicts(
    await session.execute(
      text("""
        SELECT * FROM payment_orders WHERE status = ANY(CAST(:statuses AS text[])) AND provider_payment_id IS NOT NULL
         ORDER BY provider_status_at NULLS FIRST, id
      """),
      {"statuses": list(BANK_HELD_PAYMENT_ORDER_STATUSES)},
    )
  )
  cancel_asked = await _cancel_asked_recently(run, [order for order in at_the_bank if not is_due_for_status_read(order, now)], now)
  due = [order for order in at_the_bank if is_due_for_status_read(order, now, order["id"] in cancel_asked)]
  orders = due[:_BATCH_LIMIT]
  result["deferred"] += len(due) - len(orders)

  # Unsigned payments whose invoice no longer needs paying, and those already asked about once.
  unsigned = [order for order in orders if order["status"] == "submitted"]
  unpayable = await unpayable_orders(session, unsigned)
  asked = await _closed_invoice_cancels_asked(session, [order["id"] for order in unsigned if order["id"] in unpayable])

  read = 0
  for order in reading_order(orders, run.banks):
    # Out of time: the rest keep their place at the front of the next run.
    if not run.budget.allows():
      result["deferred"] += len(orders) - read
      break
    read += 1
    bank = await run.bank_of(order["company_id"])
    if bank is None:
      continue
    provider, org_number = bank
    party = await run.party(order, org_number)
    try:
      status = await run.read_status(provider, party, order)
    except Exception:
      continue
    if status != "submitted" or order["id"] not in unpayable or (str(order["id"]), order["provider_payment_id"]) in asked:
      continue
    outcome = await cancel_for_closed_invoice(session, ReleaseActor(None, run.log), provider, party, order)
    await keep_written(session)
    if outcome in ("cancelled", "released"):
      result["cancelledForClosedInvoice"] += 1
    elif outcome == "held":
      result["heldForPerson"] += 1


def _dicts(rows: Any) -> list[_Row]:
  return [dict(row) for row in rows.mappings()]


async def _closed_invoice_cancels_asked(session: AsyncSession, order_ids: Sequence[UUID]) -> set[tuple[str, str]]:
  """The payments the status sync already asked the bank to cancel for a closed invoice, as (order, payment id): held for a person."""
  if not order_ids:
    return set()
  rows = await session.execute(
    text("""
      SELECT payment_order_id, detail ->> 'provider_payment_id' AS payment_id FROM payment_order_events
       WHERE event_type = 'cancel_requested' AND payment_order_id = ANY(:ids) AND detail ->> 'source' = 'invoice_closed'
         AND detail ->> 'provider_payment_id' <> ''
    """),
    {"ids": list(order_ids)},
  )
  return {(str(row.payment_order_id), row.payment_id) for row in rows}


async def _cancel_asked_recently(run: _Run, planned: Sequence[Mapping[str, Any]], now: datetime) -> set[UUID]:
  """The planned payments, of those given, that someone asked the bank to cancel within CANCEL_FOLLOW_DAYS (a cancel_requested event). Read
  only when a run has planned payments it would otherwise skip."""
  if not planned:
    return set()
  try:
    async with run.session.begin_nested():
      asked = await run.session.scalars(
        text("""
          SELECT payment_order_id FROM payment_order_events
           WHERE event_type = 'cancel_requested' AND occurred_at >= :since AND payment_order_id IS NOT NULL
           ORDER BY occurred_at DESC LIMIT 1000
        """),
        {"since": now - timedelta(days=CANCEL_FOLLOW_DAYS)},
      )
  except DBAPIError as error:
    # The lookup only makes some reads earlier: failing, it must not stop the reads themselves.
    run.log.error("cancel requests of planned payments could not be read", error=logged_error(error))  # noqa: TRY400 - as the TS log.error
    return set()
  return {order["id"] for order in planned} & set(asked)


# ── signings nobody finished ────────────────────────────────────────────────────────────────────────────────────


async def _settle_abandoned_signings(run: _Run) -> None:
  """settleAbandonedSignings: the signings started more than ABANDONED_SIGNING_MINUTES ago and never seen to finish."""
  session = run.session
  batches = _dicts(
    await session.execute(
      text("""
        SELECT * FROM payment_order_batches WHERE status = 'awaiting_signature' AND signing_started_at < :before
         ORDER BY signing_started_at, id LIMIT :cap
      """),
      {"before": _minutes_ago(ABANDONED_SIGNING_MINUTES), "cap": _BATCH_LIMIT},
    )
  )
  # A signing whose bank is not answering goes to the back of the list once, as a payment does: the signings of every other bank first.
  signings = [(batch, False) for batch in batches]
  for index, (batch, postponed) in enumerate(signings):
    # Out of time for another signing: it and the ones after it wait for the next run, as an unreadable one does.
    if not run.budget.allows(SIGNING_PASS_RESERVE_MS):
      run.result["deferred"] += len(signings) - index
      break
    if not batch["provider_authorisation_id"]:
      continue
    orders = _dicts(
      await session.execute(
        text("SELECT * FROM payment_orders WHERE company_id = :c AND batch_id = :b ORDER BY created_at, id"), {"c": batch["company_id"], "b": batch["id"]}
      )
    )
    # Not knowing is not the same as abandoned: without a bank to ask, the signing is left for a run that can ask.
    bank = await run.bank_of(batch["company_id"])
    if bank is None:
      continue
    if not postponed and any(order["status"] == "awaiting_signature" and not run.banks.answers(order) for order in orders):
      signings.append((batch, True))
      continue
    await _settle_abandoned_signing(run, batch, orders, *bank)


async def _payment_statuses(
  run: _Run, orders: Sequence[_Row], provider: PaymentInitiationProvider, org_number: str
) -> tuple[list[PaymentOrderStatus], bool] | None:
  """Where the signing's payments stand at the bank, and whether the bank refused to say about one of them. None when one is not known:
  not knowing is not the same as abandoned, so the signing is left for the next run."""
  statuses: list[PaymentOrderStatus] = []
  unknown = refused = False
  for order in orders:
    if order["status"] != "awaiting_signature":
      statuses.append(order["status"])
      continue
    if not order["provider_payment_id"]:
      return None
    # Not asked is not known either.
    if not run.budget.allows():
      run.result["deferred"] += 1
      return None
    party = await run.party(order, org_number)
    try:
      statuses.append(await run.read_status(provider, party, order))
    except Exception as error:
      # A payment whose status the bank refuses to give is not known to be signed or closed: the BankID decides, as for one still reading
      # unsigned. Waiting would not help, the next run is refused the same way.
      if _is_refused_read(error):
        refused = True
      else:
        unknown = True
  return None if unknown else (statuses, refused)


async def _settle_abandoned_signing(run: _Run, batch: _Row, orders: Sequence[_Row], provider: PaymentInitiationProvider, org_number: str) -> None:
  """One signing nobody was seen to finish. The bank is asked first: the person may have signed and closed the dialog before its next poll,
  and then the payments are accepted, not abandoned. While they still read unsigned, or the bank refuses the read (_is_refused_read), the
  BankID itself is asked: one that finalised is a signing the bank is still confirming; one that failed gets its payments cancelled at the
  bank and its orders let go (end_failed_signing); one still open, or unreadable, is left for the next run until
  UNANSWERED_SIGNING_MINUTES, then its orders go back to 'submitted'."""
  session, log, result = run.session, run.log, run.result
  read = await _payment_statuses(run, orders, provider, org_number)
  if read is None:
    return
  statuses, refused = read

  if not refused and statuses and all(status in _CLOSED for status in statuses):
    await _close_signing(run, batch, statuses)
    return

  # A payment still reading unsigned never alone says nobody signed: a bank may answer RCVD for minutes after a finalised BankID (crm desk
  # #1267). The BankID itself is asked.
  signed_payment = any(status in _SIGNED for status in statuses)
  party = await run.party(orders[0], org_number) if orders else None
  bank_id: SigningProgress | None = None
  if not signed_payment and party:
    # The BankID read is one more call to the bank: out of time, the signing waits for the next run.
    if not run.budget.allows():
      result["deferred"] += 1
      return
    bank_id = await _bank_id_progress(run, provider, party, batch, orders)
  bank_id_state = bank_id["state"] if bank_id else None

  if signed_payment or bank_id_state == "finalised":
    to: PaymentOrderBatchStatus = "awaiting_second_signer" if "awaiting_second_signer" in statuses else "signed"
    if await _move_attempt(session, batch, "status = :to, signed_at = now()", to=to) == 1:
      result["signedLate"] += 1
      await _log_signing(run, batch, event_type="status_changed", from_status="awaiting_signature", to_status=to, detail={"source": "status_sync"})
    await keep_written(session)
    return

  # Nobody signed and nobody can any more: the payments are cancelled at the bank and the orders let go, as when the signing poll sees the
  # BankID end. An order whose cancel the bank does not confirm stays submitted for a person. A BankID still open by the bank's word, or
  # one that cannot be read, is not known to be abandoned: the signing is left for the next run, as an unreadable payment status is.
  if bank_id_state == "failed" and bank_id and party:
    # Ending it is one cancel at the bank per payment: not started once the reads' budget is spent. An ending cut short would leave
    # payments under a signing already failed, for a person.
    if not run.budget.allows():
      result["deferred"] += 1
      return
    failure = {"reason": "SIGNING_ABANDONED", "detail": {"code": "SIGNING_ABANDONED", "provider_code": bank_id["failureCode"]}}
    attempt = {"batchId": batch["id"], "authorisationId": batch["provider_authorisation_id"]}
    stopped = await end_failed_signing(session, ReleaseActor(None, log), batch["company_id"], provider, party, attempt, orders, failure)
    await keep_written(session)
    if stopped is not None:
      result["abandoned"] += 1
    return

  # A bank that never reports the BankID failed would otherwise keep the signing waiting, and be asked, on every run. Past
  # UNANSWERED_SIGNING_MINUTES no BankID is still open, but nothing is cancelled on that inference: the orders go back to 'submitted' with
  # their payments at the bank, to sign again or cancel. A payment the bank refused to read about ends here too: Signera igen and Avbryt ask
  # the bank with the person present, and a status the bank gives later still moves the order forward.
  if batch["signing_started_at"] < _minutes_ago(UNANSWERED_SIGNING_MINUTES):
    await _put_back_to_submitted(run, batch, {"bank_id": bank_id_state or "unreadable", **({"payment_status": "refused"} if refused else {})})


_ATTEMPT = "id = :id AND company_id = :c AND provider_authorisation_id = :attempt"


def _attempt(batch: Mapping[str, Any]) -> _Row:
  """Only the BankID attempt that was read: a restart since then has its own id."""
  return {"id": batch["id"], "c": batch["company_id"], "attempt": batch["provider_authorisation_id"]}


async def _move_attempt(session: AsyncSession, batch: Mapping[str, Any], changes: str, *, from_: str = "awaiting_signature", **values: Any) -> int:
  """Move the signing while it still stands where it was read, for that attempt: how many moved, 0 when the write failed."""
  return await write_quietly(
    session, f"UPDATE payment_order_batches SET {changes} WHERE {_ATTEMPT} AND status = :from_status", {**_attempt(batch), "from_status": from_, **values}
  )


async def _log_signing(run: _Run, batch: Mapping[str, Any], **event: Any) -> None:
  await log_payment_order_events(run.session, [{"company_id": batch["company_id"], "batch_id": batch["id"], **event}], run.log)


async def _close_signing(run: _Run, batch: Mapping[str, Any], statuses: Sequence[PaymentOrderStatus]) -> None:
  """The bank closed every payment during the signing: nothing is left to sign again."""
  to: PaymentOrderBatchStatus = "failed"
  if all(status == "rejected" for status in statuses):
    to = "rejected"
  elif all(status == "cancelled" for status in statuses):
    to = "cancelled"
  try:
    async with run.session.begin_nested():
      await run.session.execute(
        text(f"UPDATE payment_order_batches SET status = :to WHERE {_ATTEMPT} AND status = 'awaiting_signature'"), {**_attempt(batch), "to": to}
      )
  except DBAPIError as error:
    # Still waiting, so the next run closes it; reported so a write that keeps failing is seen.
    run.result["errors"] += 1
    run.log.error("a signing the bank closed could not be closed", batchId=str(batch["id"]), status=to, error=logged_error(error))  # noqa: TRY400 - as the TS log.error
  await keep_written(run.session)


async def _put_back_to_submitted(run: _Run, batch: Mapping[str, Any], detail: Mapping[str, Any]) -> None:
  """The signing reset to 'created' and its orders to 'submitted', to be signed again or cancelled by a person."""
  session = run.session
  if await _move_attempt(session, batch, "status = 'created'") != 1:
    return
  try:
    async with session.begin_nested():
      await session.execute(
        text("UPDATE payment_orders SET status = 'submitted' WHERE company_id = :c AND batch_id = :id AND status = 'awaiting_signature'"),
        {"c": batch["company_id"], "id": batch["id"]},
      )
  except DBAPIError as error:
    # Orders left awaiting_signature under a reset signing are lost: this pass reads only signings still waiting, and Signera igen needs
    # them submitted (crm#2085). The signing goes back to waiting for the same attempt, so the next run does this again; one restarted or
    # stopped meanwhile is not touched.
    back = await _move_attempt(session, batch, "status = 'awaiting_signature'", from_="created")
    run.result["errors"] += 1
    run.log.error(  # noqa: TRY400 - as the TS log.error
      "orders of an abandoned signing could not go back to submitted", batchId=str(batch["id"]), retried=back == 1, error=logged_error(error)
    )
    await keep_written(session)
    return
  run.result["abandoned"] += 1
  await _log_signing(run, batch, event_type="error", detail={"code": "SIGNING_ABANDONED", **detail})
  await keep_written(session)


async def _bank_id_progress(
  run: _Run, provider: PaymentInitiationProvider, party: PaymentPartyContext, batch: _Row, orders: Sequence[_Row]
) -> SigningProgress | None:
  """Where a signing's current BankID stands, read unattended with the party its payments were created with; None when it cannot be read
  (counted as an error)."""
  target = signing_target_of(batch, orders)
  if target is None:
    return None
  await keep_written(run.session)
  try:
    return await provider.poll_signing(party, target, batch["provider_authorisation_id"], batch["signing_method"] or "qr")
  except Exception as error:
    run.result["errors"] += 1
    run.log.warning("BankID of an unfinished signing could not be read", batchId=str(batch["id"]), code=_error_code(error))
    return None


# ── the signer's IP address ─────────────────────────────────────────────────────────────────────────────────────


async def _forget_ips_of_closed_signings(run: _Run) -> None:
  """forgetIpsOfClosedSignings: the signer's IP address (payment_batch_psus.psu_ip_address) is personal data kept only for the unattended
  reads and cancels of the signing's payments: once none of its orders is at the bank (every one final, released back to approved, or moved
  to a newer signing), nothing reads it again and it is cleared. No order joins a signing after its start, so a signing found closed stays
  closed. Additive like the debit sweeps: a failure is one error line and the next run tries again."""
  try:
    async with run.session.begin_nested():
      cleared = await run.session.execute(
        text("""
          WITH kept AS (SELECT batch_id FROM payment_batch_psus WHERE psu_ip_address IS NOT NULL LIMIT :cap)
          UPDATE payment_batch_psus p SET psu_ip_address = NULL
            FROM kept
           WHERE p.batch_id = kept.batch_id
             AND NOT EXISTS (SELECT 1 FROM payment_orders o WHERE o.batch_id = kept.batch_id AND o.status = ANY(CAST(:statuses AS text[])))
          RETURNING p.batch_id
        """),
        {"cap": _IP_SWEEP_LIMIT, "statuses": list(BANK_HELD_PAYMENT_ORDER_STATUSES)},
      )
      run.result["forgottenIps"] += len(cleared.all())
  except Exception as error:
    run.result["errors"] += 1
    run.log.error("signer IP addresses of closed signings could not be cleared", error=logged_error(error))  # noqa: TRY400 - as the TS log.error
  await keep_written(run.session)
