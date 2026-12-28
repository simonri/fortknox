"""Port of tests/pg/posting-parity-ledger.pg.test.ts: the posting port, step 2i. Booking output does not change when the
ledger's own doors (manual vouchers, storno and corrections, the reopen of a closed year, the reconciliation residual, the
sandbox seed) move onto the port.

Each producer is driven through its real door on a freshly seeded aktiebolag: the voucher form (posted at once, a draft
posted from the draft list, a momsredovisning from its template), the v1 voucher API, the staged create_voucher approval
(and one whose inbox claim is refused, so its voucher is reversed), the storno, correction and recordate doors on the
dashboard, v1 and as a staged approval, the momsdeklaration's basis fix, the reconciliation worksheet's residual, and the
owner's reopen of a year closed with a bokslut (its own company). Every verifikat a door writes is dumped normalised with
what the doors write beside it, and compared with the committed fixture (tests/fixtures/posting-parity-ledger.fixture.json),
taken before these doors went through the port. A flow's setup (the verifikat it reverses or corrects) is not part of its
dump. With POSTING_EVENTS=shadow the dump is the same and every verifikat has exactly one event. A failed event or link
write still books under shadow; under strict every door stops before a voucher number is drawn, and no gap is left.

What is not real:

- The dashboard doors are the routes. The v1 routes (public_api.api.05 and .06) and agent's commitPendingOperation are not
  ported: the calls they make to the posting port and its neighbours are below, as the API key and in the operation's scope.
- The sandbox seed (onboarding.api.01) is not ported, so its flow, the last one and in a company of its own, is compared in
  tests of its own that wait for it.
- The TIC snapshot refresh, as in the TS. The TS's PostgREST shim and its grammar assertion have no counterpart.
- Amounts are compared through trim_scale. The refusing triggers stand from the start and are switched on by a session
  setting, where the TS created and dropped them: one transaction holds both the DDL and the postings.
"""

import json
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
import time_machine
from api.agent import commit_scope
from api.agent import service as agent
from api.bookkeeping import document_service, engine, journal_entry_corrections, posting_port, voucher_warnings_guard
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.bank_line_business_events import own_rows_storno_business_event
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.journal_rpc import detect_voucher_gaps
from api.bookkeeping.ledger_business_events import correction_business_events, manual_voucher_business_event, voucher_storno_business_event
from api.bookkeeping.link_stamp import link_basis_columns
from api.common.dates import today_iso_stockholm
from api.documents.inbox_item_claim import ClaimOptions, claim_inbox_item_or_reverse_entry, read_inbox_item_booking_state
from api.models.user import User
from api.reconciliation import voucher_bank_link
from api.settings import settings
from api.tests.bookkeeping.test_pg_posting_parity_accruals import event_links, last_voucher_number, link_counts, rows
from api.tests.fixtures.payroll import insert_row
from api.tests.fixtures.pg import insert_cash_account, insert_fiscal_period, insert_transaction, scalar, set_active_company
from api.tests.integrity import test_pg_fiscal_year_reopen as closed_year
from api.tests.invoicing.test_pg_posting_parity_invoices import fixture as trimmed_fixture
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.purchasing.test_pg_posting_parity_supplier_payments import EVENT_TABLES, LIVE, USER, dump_entries
from api.tests.salary import test_pg_posting_parity_payroll as payroll_parity
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-ledger.fixture.json"
SANDBOX = "route:POST /api/sandbox/seed"
SANDBOX_NOW = datetime(2026, 5, 15, 10, 0, tzinfo=UTC)
JOURNAL = "/bookkeeping/journal-entries"
log = structlog.get_logger("pg-parity-ledger")

type Rows = list[tuple[str, int, int]]

OFFICE: Rows = [("6110", 400, 0), ("2641", 100, 0), ("1930", 0, 500)]
SCREEN: Rows = [("5410", 400, 0), ("2641", 100, 0), ("1930", 0, 500)]
FEE: Rows = [("6570", 50, 0), ("1930", 0, 50)]


@dataclass(frozen=True)
class Door:
  """What a door answered: its HTTP status (a staged approval's outcome as 200 or 409) and body."""

  status: int
  body: str = ""

  @property
  def data(self) -> dict[str, Any]:
    return json.loads(self.body)["data"]

  def ok(self) -> "Door":
    assert self.status in (200, 201), self.body
    return self


@dataclass(frozen=True)
class Seed:
  """An aktiebolag under faktureringsmetoden with 2025 and 2026 open and a bank account; the test user owns it."""

  session: AsyncSession
  client: httpx.AsyncClient
  user_id: UUID
  company_id: UUID
  period_2026: UUID
  period_2025: UUID
  cash_account_id: UUID

  @property
  def ctx(self) -> OperationContext:
    return OperationContext(self.session, self.company_id, self.user_id, log)

  @property
  def api_key(self) -> CommitActor:
    return CommitActor(type="api_key", label="Bokföringsnyckel", user_id=self.user_id)


@dataclass(frozen=True)
class Records:
  """What a flow acted on: the ids its events name."""

  entry: str | None = None
  transaction: str | None = None
  inbox: str | None = None
  document: str | None = None
  period: str | None = None
  operation: str | None = None
  # A flow that books in a company of its own.
  company_id: UUID | None = None
  # The verifikat of the flow's setup.
  setup: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ExpectedEvent:
  """One business event shadow mode records for a flow, and the source type of the verifikat it is linked to. An
  `occurred_on` of None is the day of the act: a storno or a correction is dated the day it is made."""

  kind: str
  entry: str
  link_basis: str
  occurred_on: str | None = None
  role: Literal["produced", "reversal", "correction"] = "produced"
  subject: Literal["entry", "inbox", "transaction", "period"] | None = None
  category: str | None = None
  amount: int | None = None
  direction: str | None = None
  # The rule source mapping_version names.
  mapping_source: str | None = None
  # The evidence names the flow's inbox item and its underlag.
  inbox_evidence: bool = False
  # A staged approval: the flow's operation is the event's pending operation and its evidence.
  staged: bool = False


@dataclass(frozen=True)
class Flow:
  """One scripted booking through a real door."""

  name: str
  run: Callable[[Seed], Awaitable[Records]]
  events: tuple[ExpectedEvent, ...]


# ── the doors ────────────────────────────────────────────────────────────────────────────────────────────────────────


def lines(entries: Rows, **texts: str) -> list[dict[str, Any]]:
  """`texts`: line descriptions by account, as a6110='Pärmar'."""
  return [
    {
      "account_number": account,
      "debit_amount": debit,
      "credit_amount": credit,
      **({"line_description": texts[f"a{account}"]} if f"a{account}" in texts else {}),
    }
    for account, debit, credit in entries
  ]


def voucher(seed: Seed, entry_date: str, description: str, entries: list[dict[str, Any]], **fields: Any) -> dict[str, Any]:
  return {"fiscal_period_id": str(seed.period_2026), "entry_date": entry_date, "description": description, **fields, "lines": entries}


async def post_setup_entry(seed: Seed, entry_date: str, description: str, entries: Rows, **fields: Any) -> str:
  """A verifikat the flows act on, posted through the engine directly and never dumped."""
  tagged = [{**line, "dimensions": {"1": "BUTIK"}} if line["account_number"] in ("6110", "6540") else line for line in lines(entries)]
  body = {**voucher(seed, entry_date, description, tagged, **fields), "source_type": "manual"}
  entry = await run_with_actor(USER, lambda: engine.create_journal_entry(seed.session, seed.company_id, seed.user_id, body))
  return str(entry["id"])


async def post(seed: Seed, path: str, body: dict[str, Any] | None = None) -> Door:
  """A dashboard route, as the signed-in owner."""
  response = await seed.client.post(path, json=body)
  return Door(response.status_code, response.text)


async def commit_draft(seed: Seed, draft: Door) -> Door:
  return await post(seed, f"{JOURNAL}/{draft.data['id']}/commit") if draft.status == 200 else draft


async def form_draft(seed: Seed, body: dict[str, Any]) -> Door:
  """A draft saved in the voucher form, then posted from the draft list."""
  return await commit_draft(seed, await post(seed, f"{JOURNAL}?as_draft=true", body))


async def as_api_key(seed: Seed, work: Callable[[], Awaitable[Any]]) -> Door:
  """A v1 route's posting, as the API key: 500 when it raises."""
  try:
    data = await run_with_actor(seed.api_key, work)
  except Exception as err:
    return Door(500, repr(err))
  return Door(200, json.dumps({"data": data}, default=str))


async def v1_draft(seed: Seed, body: dict[str, Any]) -> Door:
  """v1 journal-entries and each entry of journal-entries/batch-create: a draft with its event. The schema's source type is
  manual unless the caller labels it."""
  input_ = {"source_type": "manual", **body}

  def event() -> dict[str, Any]:
    return manual_voucher_business_event(source_type=input_["source_type"], entry_date=body["entry_date"], link_basis=link_basis_columns("user_created"))

  return await as_api_key(seed, lambda: posting_port.draft_journal_entry(seed.session, seed.company_id, seed.user_id, event=event, input_=input_))


async def v1_commit(seed: Seed, entry_id: str, body: dict[str, Any]) -> Door:
  """v1 journal-entries/{id}/commit."""

  async def door() -> engine.Entry:
    posted = await posting_port.commit_journal_entry(seed.session, seed.company_id, seed.user_id, entry_id=entry_id)
    met = {"journal_entry_id": entry_id, "entry_date": body["entry_date"], "lines": body["lines"]}
    await voucher_bank_link.link_open_bank_rows_to_voucher(seed.session, seed.company_id, seed.user_id, met, log)
    return posted

  return await as_api_key(seed, door)


async def v1_draft_then_commit(seed: Seed, body: dict[str, Any]) -> Door:
  draft = await v1_draft(seed, body)
  return await v1_commit(seed, draft.data["id"], body) if draft.status == 200 else draft


async def reverse_entry(ctx: OperationContext, entry_id: str, reversal_date: str | None = None) -> engine.Entry:
  """The storno the v1 route and commitReverseEntry make."""
  return await posting_port.reverse_journal_entry(
    ctx.session,
    ctx.company_id,
    ctx.user_id,
    entry_id=entry_id,
    reversal_date=reversal_date,
    options={"allowDeepChain": False},
    event=lambda: voucher_storno_business_event(entry_id=entry_id, occurred_on=today_iso_stockholm(), link_basis=link_basis_columns("user_created")),
  )


async def correct_entry(ctx: OperationContext, entry_id: str, entries: list[dict[str, Any]], description: str | None = None) -> dict[str, Any]:
  """The rättelse the v1 route and commitCorrectEntry make."""
  result = await posting_port.correct_journal_entry(
    ctx.session,
    ctx.company_id,
    ctx.user_id,
    entry_id=entry_id,
    **correction_business_events(entry_id=entry_id, occurred_on=today_iso_stockholm, link_basis=lambda: link_basis_columns("user_created")),
    correction={"lines": entries, "options": {"description": description, "allow_deep_chain": False, "in_first_open_period_when_locked": True}},
  )
  await voucher_bank_link.link_open_bank_rows_to_corrected_voucher(ctx.session, ctx.company_id, ctx.user_id, result["corrected"]["id"], log)
  return result


async def redate_entry(ctx: OperationContext, entry_id: str, new_entry_date: str) -> dict[str, Any]:
  """The journal-entries.redate operation, behind the v1 route and the staged redate_entry."""
  outcome = await journal_entry_corrections.redate_journal_entry(
    ctx, entry_id, {"new_entry_date": new_entry_date}, posting=lambda: {"linkBasis": link_basis_columns("user_created")}
  )
  if not outcome.ok:
    raise RuntimeError(repr(outcome))
  return outcome.data


async def create_voucher(ctx: OperationContext, params: Mapping[str, Any]) -> dict[str, Any]:
  """commit.ts commitCreateVoucher for a manual voucher and one that books an inbox item."""
  session, company_id, user_id = ctx.session, ctx.company_id, ctx.user_id
  inbox_item_id, document_id = params.get("inbox_item_id"), params.get("document_id")
  if inbox_item_id:
    booking = await read_inbox_item_booking_state(session, company_id, inbox_item_id)
    assert (booking["state"], booking["replaces"]) == ("open", None), booking
  typed = {"entry_date": params["entry_date"], "description": params["description"], "lines": params["lines"]}
  guard = await voucher_warnings_guard.run_voucher_warnings_guard(session, company_id, typed, log, acknowledged=[])  # type: ignore[arg-type]
  assert guard["ok"], guard

  def event() -> dict[str, Any]:
    return manual_voucher_business_event(
      source_type="manual",
      entry_date=params["entry_date"],
      link_basis=link_basis_columns("user_created"),
      inbox_item_id=inbox_item_id,
      document_id=document_id if inbox_item_id else None,
    )

  entry = await posting_port.post_journal_entry(
    session,
    company_id,
    user_id,
    event=event,
    input_={**typed, "fiscal_period_id": params["fiscal_period_id"], "source_type": "manual", "notes": params.get("notes")},
    commit_method="user_accept",
  )
  if inbox_item_id:

    def storno_event() -> dict[str, Any]:
      return own_rows_storno_business_event("inbox_item", inbox_item_id, today_iso_stockholm(), link_basis_columns("system_derived"))

    claim = await claim_inbox_item_or_reverse_entry(session, company_id, user_id, inbox_item_id, entry["id"], ClaimOptions(storno_event=storno_event))
    if claim["status"] != "claimed":
      raise RuntimeError(f"Verifikationen kunde inte kopplas till underlaget och har återförts med en storno: {claim}")
    if document_id:
      await document_service.link_to_journal_entry(session, company_id, document_id, entry["id"], link_basis_columns("user_created"))
  met = {"journal_entry_id": entry["id"], "entry_date": params["entry_date"], "lines": params["lines"]}
  await voucher_bank_link.link_open_bank_rows_to_voucher(session, company_id, user_id, met, log)
  return entry


async def commit_pending_operation(
  session: AsyncSession, user_id: UUID, company_id: UUID, operation: Mapping[str, Any], *, commit_method: str, actor: Mapping[str, Any]
) -> dict[str, Any]:
  """commit.ts commitPendingOperation in brief: the staged ledger doors, each inside the operation's scope."""
  ctx, params = OperationContext(session, company_id, user_id, log), operation["params"]

  async def execute() -> dict[str, Any]:
    match operation["operation_type"]:
      case "create_voucher":
        return await create_voucher(ctx, params)
      case "reverse_entry":
        return await reverse_entry(ctx, params["entry_id"])
      case "correct_entry":
        return await correct_entry(ctx, params["entry_id"], params["lines"], params.get("description"))
      case "redate_entry":
        return await redate_entry(ctx, params["journal_entry_id"], params["new_entry_date"])
      case other:
        raise AssertionError(other)

  try:
    data = await commit_scope.run_in_operation_commit(str(operation["id"]), execute)
  except AssertionError:
    raise
  except Exception as err:
    return {"status": "failed", "error": repr(err)}
  return {"status": "committed", "data": data}


async def approve(seed: Seed, operation_type: str, params: dict[str, Any]) -> tuple[str, Door]:
  """Stage the operation as the MCP door leaves it and approve it as the owner does in the app: its id and outcome."""
  [operation] = await rows(
    seed.session,
    """
    INSERT INTO pending_operations
      (user_id, company_id, operation_type, status, title, params, preview_data, actor_type, actor_label, risk_level)
    VALUES (:u, :c, :t, 'pending', :title, CAST(:params AS jsonb), '{}'::jsonb, 'api_key', 'Bokföringsagent', 'high') RETURNING *
    """,
    u=seed.user_id,
    c=seed.company_id,
    t=operation_type,
    title=f"pg parity {operation_type}",
    params=json.dumps(params),
  )

  async def commit() -> dict[str, Any]:
    return await agent.commit_pending_operation(seed.session, seed.user_id, seed.company_id, operation, commit_method="user_accept", actor={"type": "user"})

  result = await run_with_actor(USER, commit)
  return str(operation["id"]), Door(200 if result["status"] == "committed" else 409, json.dumps(result, default=str))


async def staged(seed: Seed, operation_type: str, params: dict[str, Any], *, status: int = 200, **ids: Any) -> Records:
  operation_id, outcome = await approve(seed, operation_type, params)
  assert outcome.status == status, outcome.body
  return Records(operation=operation_id, **ids)


async def fix_basis(seed: Seed, entry_id: str) -> Door:
  return await post(seed, "/reports/vat-declaration/rc-basis-gaps/fix", {"entryId": entry_id, "supplierType": "eu_business", "supplyType": "service"})


async def book_residual(seed: Seed, entry_id: str, transaction_id: str) -> Door:
  body = {"external_ids": [transaction_id], "journal_entry_id": entry_id, "kind": "bank_fee"}
  return await post(seed, f"/reconciliation/accounts/bank:{seed.cash_account_id}/residual", body)


async def bank_row(seed: Seed, day: str, description: str, amount: int) -> str:
  """A bank line on the seeded bank account, as the feed leaves it."""
  day_ = date.fromisoformat(day)
  return str(
    await insert_transaction(
      seed.session, seed.company_id, seed.user_id, amount=amount, transaction_date=day_, description=description, cash_account_id=seed.cash_account_id
    )
  )


# ── the flows ────────────────────────────────────────────────────────────────────────────────────────────────────────


async def _form(seed: Seed) -> Records:
  body = voucher(seed, "2026-02-03", "Kontorsmaterial, Clas Ohlson", lines(OFFICE, a6110="Pärmar"), notes="Kvitto i pärmen")
  (await post(seed, JOURNAL, body)).ok()
  return Records()


async def _form_draft(seed: Seed) -> Records:
  (await form_draft(seed, voucher(seed, "2026-02-04", "Skärm till kontoret", lines(SCREEN), voucher_series="B"))).ok()
  return Records()


async def _vat_template(seed: Seed) -> Records:
  settled = lines([("2611", 2500, 0), ("2641", 0, 900), ("2650", 0, 1600)])
  (await post(seed, JOURNAL, voucher(seed, "2026-02-12", "Momsredovisning januari", settled, source_type="vat_settlement"))).ok()
  return Records()


async def _v1_draft(seed: Seed) -> Records:
  (await v1_draft_then_commit(seed, voucher(seed, "2026-02-05", "Bankavgift februari", lines(FEE)))).ok()
  return Records()


async def _v1_batch(seed: Seed) -> Records:
  order = lines([("1510", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)])
  bodies = [
    voucher(seed, "2026-01-15", "Order 1001", order, source_type="webshop_order"),
    voucher(seed, "2026-02-06", "Porto", lines([("6250", 120, 0), ("1930", 0, 120)])),
  ]
  drafts = [(await v1_draft(seed, body)).ok().data["id"] for body in bodies]
  for draft_id, body in zip(drafts, bodies, strict=True):
    (await v1_commit(seed, draft_id, body)).ok()
  return Records()


async def _staged_create(seed: Seed) -> Records:
  return await staged(seed, "create_voucher", voucher(seed, "2026-02-07", "Skärm, agentens förslag", lines(SCREEN), notes="Underlag mejlat"))


async def _staged_create_claim_refused(seed: Seed) -> Records:
  document_id, item_id = str(uuid4()), str(uuid4())
  owner = {"company_id": seed.company_id, "user_id": seed.user_id}
  name = "kvitto-ledger-1.pdf"
  stored = {"storage_path": f"documents/{seed.company_id}/{name}", "file_name": name, "sha256_hash": f"sha-{name}", "mime_type": "application/pdf"}
  await insert_row(seed.session, "document_attachments", {"id": document_id, **owner, **stored})
  extracted = json.dumps({"documentKind": "receipt", "totals": {"total": 500}, "invoice": {"currency": "SEK"}})
  await insert_row(seed.session, "invoice_inbox_items", {"id": item_id, **owner, "document_id": document_id, "extracted_data": extracted})
  params = {**voucher(seed, "2026-02-08", "Kvitto Clas Ohlson", lines(OFFICE)), "inbox_item_id": item_id, "document_id": document_id}
  async with refusing(seed.session, "invoice_inbox_items"):
    return await staged(seed, "create_voucher", params, status=409, inbox=item_id, document=document_id)


async def _reverse(seed: Seed) -> Records:
  entry_id = await post_setup_entry(seed, "2026-02-10", "Felbokad kontorsvara", OFFICE, notes="Dubblett")
  (await post(seed, f"{JOURNAL}/{entry_id}/reverse")).ok()
  return Records(entry=entry_id)


async def _v1_reverse(seed: Seed) -> Records:
  entry_id = await post_setup_entry(seed, "2026-02-11", "Dubbelbokad bankavgift", FEE)
  (await as_api_key(seed, lambda: reverse_entry(seed.ctx, entry_id, "2026-02-28"))).ok()
  return Records(entry=entry_id)


async def _staged_reverse(seed: Seed) -> Records:
  entry_id = await post_setup_entry(seed, "2026-02-13", "Felbokad skärm", SCREEN)
  return await staged(seed, "reverse_entry", {"entry_id": entry_id}, entry=entry_id)


async def _correct(seed: Seed) -> Records:
  entry_id = await post_setup_entry(seed, "2026-02-14", "Kontorsmaterial", OFFICE, notes="Kvitto i pärmen")
  body = {"description": "Rättelse: skärm, inte kontorsmaterial", "lines": lines(SCREEN, a5410="Skärm")}
  (await post(seed, f"{JOURNAL}/{entry_id}/correct", body)).ok()
  return Records(entry=entry_id)


async def _v1_correct(seed: Seed) -> Records:
  entry_id = await post_setup_entry(seed, "2026-02-15", "Bankavgift", FEE)
  (await as_api_key(seed, lambda: correct_entry(seed.ctx, entry_id, lines([("6064", 50, 0), ("1930", 0, 50)])))).ok()
  return Records(entry=entry_id)


async def _staged_correct(seed: Seed) -> Records:
  entry_id = await post_setup_entry(seed, "2026-02-16", "Skärm", SCREEN)
  corrected = lines([("1220", 400, 0), ("2641", 100, 0), ("1930", 0, 500)])
  return await staged(seed, "correct_entry", {"entry_id": entry_id, "description": "Rättelse: inventarie", "lines": corrected}, entry=entry_id)


async def _recordate(seed: Seed) -> Records:
  entry_id = await post_setup_entry(seed, "2026-02-17", "Hyra december", [("5010", 8000, 0), ("1930", 0, 8000)])
  (await post(seed, f"{JOURNAL}/{entry_id}/recordate", {"new_entry_date": "2025-12-17"})).ok()
  return Records(entry=entry_id)


async def _v1_redate(seed: Seed) -> Records:
  entry_id = await post_setup_entry(seed, "2026-02-18", "El december", [("5020", 900, 0), ("1930", 0, 900)])
  (await as_api_key(seed, lambda: redate_entry(seed.ctx, entry_id, "2025-12-18"))).ok()
  return Records(entry=entry_id)


async def _staged_redate(seed: Seed) -> Records:
  entry_id = await post_setup_entry(seed, "2026-02-19", "Telefon december", [("6212", 300, 0), ("1930", 0, 300)])
  return await staged(seed, "redate_entry", {"journal_entry_id": entry_id, "new_entry_date": "2025-12-19"}, entry=entry_id)


async def _basis_fix(seed: Seed) -> Records:
  hosting: Rows = [("6540", 10000, 0), ("2440", 0, 10000), ("2645", 2500, 0), ("2614", 0, 2500)]
  entry_id = await post_setup_entry(seed, "2026-02-20", "Hosting, EU-leverantör", hosting)
  (await fix_basis(seed, entry_id)).ok()
  return Records(entry=entry_id)


async def _residual(seed: Seed) -> Records:
  entry_id = await post_setup_entry(seed, "2026-02-21", "Leverantörsbetalning", [("2440", 1000, 0), ("1930", 0, 1000)])
  transaction_id = await bank_row(seed, "2026-02-21", "Betalning Leverantör AB", -1010)
  (await book_residual(seed, entry_id, transaction_id)).ok()
  return Records(entry=entry_id, transaction=transaction_id)


async def reopen_closed_year(seed: Seed) -> tuple[Door, Records]:
  """A company of its own whose 2025 is closed with a bokslut, 2026 holding the IB and the 2099 -> 2098 omföring, with
  nothing registered at Bolagsverket; its owner reopens 2025."""
  books = await closed_year.seed(seed.session, seed.user_id)
  setup = frozenset(await source_types(seed.session, books.company_id))
  body = {"confirm_name": "2025", "confirm_annual_report_not_adopted": True}
  answer = await post(seed, f"/bookkeeping/fiscal-periods/{books.closed_id}/reopen", body)
  await set_active_company(seed.session, seed.user_id, seed.company_id)
  return answer, Records(company_id=books.company_id, period=str(books.closed_id), setup=setup)


async def _reopen(seed: Seed) -> Records:
  answer, records = await reopen_closed_year(seed)
  answer.ok()
  return records


async def seed_sandbox(seed: Seed) -> tuple[Door, UUID]:
  """An anonymous visitor's demo company, on the TS's fixed clock."""
  with time_machine.travel(SANDBOX_NOW, tick=False):
    answer = await post(seed, "/sandbox/seed")
  company_id = await scalar(seed.session, "SELECT company_id FROM sandbox_seed_attempts WHERE user_id = :u", u=seed.user_id)
  return answer, company_id


PERSON, KEY, STAGED = "user_created", "client_asserted", "agent_proposed_user_approved"


def manual(link_basis: str, occurred_on: str, **more: Any) -> ExpectedEvent:
  return ExpectedEvent("ledger.manual", "manual", link_basis, occurred_on, staged=link_basis == STAGED, **more)


def storno(link_basis: str, subject: Literal["entry", "inbox", "period"] = "entry", **more: Any) -> ExpectedEvent:
  return ExpectedEvent("ledger.storno", "storno", link_basis, role="reversal", subject=subject, **{"staged": link_basis == STAGED, **more})


def correction(link_basis: str, mapping_source: str | None = None) -> tuple[ExpectedEvent, ...]:
  corrected = ExpectedEvent(
    "ledger.correction", "correction", link_basis, role="correction", subject="entry", mapping_source=mapping_source, staged=link_basis == STAGED
  )
  return (storno(link_basis), corrected)


FLOWS = (
  Flow("dashboard: a manual voucher posted from the form", _form, (manual(PERSON, "2026-02-03"),)),
  Flow("dashboard: a draft saved, then posted from the draft list", _form_draft, (manual(PERSON, "2026-02-04"),)),
  Flow("dashboard: a momsredovisning booked from its template", _vat_template, (ExpectedEvent("vat.settled", "vat_settlement", PERSON, "2026-02-12"),)),
  Flow("v1: a draft created on an API key, then committed", _v1_draft, (manual(KEY, "2026-02-05"),)),
  Flow(
    "v1: batch-create of a webshop order an integration labels and a manual voucher, each committed",
    _v1_batch,
    (ExpectedEvent("sale.webshop_order", "webshop_order", KEY, "2026-01-15"), manual(KEY, "2026-02-06")),
  ),
  Flow("staged: create_voucher approved", _staged_create, (manual(STAGED, "2026-02-07"),)),
  Flow(
    "staged: create_voucher of a kvitto whose inbox claim is refused, so the voucher is reversed",
    _staged_create_claim_refused,
    # The storno is the door's own compensation of the claim it lost: of the inbox item, nobody chose it.
    (manual(STAGED, "2026-02-08", inbox_evidence=True), storno("system_derived", "inbox", staged=True)),
  ),
  Flow("dashboard: a posted voucher reversed", _reverse, (storno(PERSON),)),
  Flow("v1: a posted voucher reversed on a later date in its year", _v1_reverse, (storno(KEY),)),
  Flow("staged: reverse_entry approved", _staged_reverse, (storno(STAGED),)),
  Flow("dashboard: a posted voucher corrected with new lines and its own text", _correct, correction(PERSON)),
  Flow("v1: a posted voucher corrected", _v1_correct, correction(KEY)),
  Flow("staged: correct_entry approved", _staged_correct, correction(STAGED)),
  Flow("dashboard: a posted voucher moved to the year before (recordate)", _recordate, correction(PERSON)),
  Flow("v1: a posted voucher moved to the year before (redate)", _v1_redate, correction(KEY)),
  Flow("staged: redate_entry approved", _staged_redate, correction(STAGED)),
  Flow("momsdeklaration: the basis a reverse-charge verifikat lacks added by correction", _basis_fix, correction(PERSON, "se.vat-rc-basis-fix")),
  Flow(
    "reconciliation: a bank fee booked as the residual of a selection",
    _residual,
    (
      manual(
        PERSON,
        "2026-02-21",
        subject="transaction",
        category="expense.bank_fees",
        amount=10,
        direction="out",
        mapping_source="se.reconciliation-residual",
      ),
    ),
  ),
  Flow("fiscal year reopen: the bokslut of a closed year reversed by the owner", _reopen, (storno(PERSON, "period"),) * 3),
)
SANDBOX_FLOW = "sandbox seed: an anonymous visitor gets a demo company with its ledger history, invoice and payroll"


# ── the dump ─────────────────────────────────────────────────────────────────────────────────────────────────────────


async def source_types(session: AsyncSession, company_id: UUID) -> dict[str, str]:
  """Every verifikat of the company, live or not, with its source type."""
  found = await rows(session, "SELECT id::text AS id, source_type FROM journal_entries WHERE company_id = :c", c=company_id)
  return {entry["id"]: entry["source_type"] for entry in found}


def voucher_sql(alias: str) -> str:
  return f"{alias}.voucher_series || coalesce({alias}.voucher_number::text, '-') || ':' || {alias}.status"


async def dump(session: AsyncSession, company_id: UUID, entry_ids: list[str]) -> list[dict[str, Any]]:
  """dump_entries, each verifikat with the original it reverses or corrects."""
  originals = await rows(
    session,
    f"""
    SELECT je.id::text AS id,
           (SELECT {voucher_sql("o")} FROM journal_entries o WHERE o.id = je.reverses_id) AS reverses,
           (SELECT {voucher_sql("o")} FROM journal_entries o WHERE o.id = je.correction_of_id) AS corrects
      FROM journal_entries je
     WHERE je.company_id = :c AND je.id = ANY(CAST(:ids AS uuid[]))
     ORDER BY je.voucher_series, je.voucher_number NULLS LAST, je.entry_date, je.description, je.created_at
    """,
    c=company_id,
    ids=entry_ids,
  )
  dumped = []
  for original in originals:
    [entry] = await dump_entries(session, company_id, [original.pop("id")])
    dumped.append({**entry, **original})
  return dumped


REGISTER = {
  "transactions": f"""
    SELECT t.date::text AS date, t.description, trim_scale(t.amount)::text AS amount, t.category, {voucher_sql("je")} AS voucher
      FROM transactions t LEFT JOIN journal_entries je ON je.id = t.journal_entry_id
     WHERE t.company_id = :c ORDER BY t.date, t.description
  """,
  "links": f"""
    SELECT t.description AS transaction, {voucher_sql("je")} AS voucher, trim_scale(l.allocated_amount)::text AS allocated_amount, l.role, l.link_basis
      FROM transaction_voucher_links l
      JOIN transactions t ON t.id = l.transaction_id
      JOIN journal_entries je ON je.id = l.journal_entry_id
     WHERE l.company_id = :c ORDER BY t.description, je.voucher_number
  """,
  "inbox": f"""
    SELECT d.file_name, {voucher_sql("je")} AS voucher
      FROM invoice_inbox_items i
      LEFT JOIN document_attachments d ON d.id = i.document_id
      LEFT JOIN journal_entries je ON je.id = i.created_journal_entry_id
     WHERE i.company_id = :c ORDER BY d.file_name
  """,
}
REOPENED_PERIODS = f"""
  SELECT p.name, p.is_closed, p.locked_at IS NOT NULL AS locked, {voucher_sql("ce")} AS closing_entry, {voucher_sql("ob")} AS opening_balance_entry
    FROM fiscal_periods p
    LEFT JOIN journal_entries ce ON ce.id = p.closing_entry_id
    LEFT JOIN journal_entries ob ON ob.id = p.opening_balance_entry_id
   WHERE p.company_id = :c ORDER BY p.period_start, p.name
"""


def fixture() -> tuple[dict[str, Any], dict[str, Any]]:
  """The recorded dumps and register, and apart from them the sandbox seed's dump."""
  recorded = trimmed_fixture(FIXTURE)
  *dumps, sandbox = recorded["dumps"]
  assert sandbox["flow"] == SANDBOX_FLOW
  return {**recorded, "dumps": dumps}, sandbox


@dataclass(frozen=True)
class FlowRun:
  # {dumps, register}, as the fixture holds them.
  recorded: dict[str, Any]
  # Per flow: what it acted on, and the verifikat its door wrote with their source types.
  posted: list[tuple[Flow, Records, dict[str, str]]]


async def run_flows(seed: Seed) -> FlowRun:
  dumps: list[dict[str, Any]] = []
  posted: list[tuple[Flow, Records, dict[str, str]]] = []
  reopened: UUID | None = None
  for flow in FLOWS:
    before = await source_types(seed.session, seed.company_id)
    records = await flow.run(seed)
    company_id = records.company_id or seed.company_id
    reopened = records.company_id or reopened
    not_written = {*before, records.entry, *records.setup}
    written = {entry_id: source for entry_id, source in (await source_types(seed.session, company_id)).items() if entry_id not in not_written}
    assert written, f"{flow.name}: the door wrote a verifikat"
    posted.append((flow, records, written))
    dumps.append({"flow": flow.name, "entries": await dump(seed.session, company_id, list(written))})
  register = {table: await rows(seed.session, sql, c=seed.company_id) for table, sql in REGISTER.items()}
  register["reopenedCompanyPeriods"] = await rows(seed.session, REOPENED_PERIODS, c=reopened)
  return FlowRun({"dumps": dumps, "register": register}, posted)


async def assert_no_voucher_gaps(seed: Seed) -> None:
  """Every series of the company's years has no unexplained gap."""
  series = await rows(
    seed.session,
    "SELECT DISTINCT fiscal_period_id, voucher_series FROM journal_entries WHERE company_id = :c AND voucher_number > 0",
    c=seed.company_id,
  )
  assert series
  for found in series:
    assert await detect_voucher_gaps(seed.session, seed.company_id, found["fiscal_period_id"], found["voucher_series"]) == [], found


# ── the world ────────────────────────────────────────────────────────────────────────────────────────────────────────


@asynccontextmanager
async def refusing(
  session: AsyncSession, table: Literal["business_events", "business_event_entries", "invoice_inbox_items"], rows_: str = "on"
) -> AsyncIterator[None]:
  """While the block runs the database refuses every write of its trigger on the table, or (`rows_`) those of links with
  that role."""
  statement = text("SELECT set_config(:name, :value, false)")
  await session.execute(statement, {"name": f"pgtest.refuse_{table}", "value": rows_})
  try:
    yield
  finally:
    await session.execute(statement, {"name": f"pgtest.refuse_{table}", "value": ""})


@pytest_asyncio.fixture
async def db(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncSession:
  """The test's session with the refusing triggers (`refusing` switches them on) and agent's stand-ins."""
  await session.execute(
    text("""
      CREATE FUNCTION pg_test_ledger_refuse() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        IF current_setting('pgtest.refuse_' || TG_TABLE_NAME, true) IN ('on', to_jsonb(NEW)->>'role') THEN
          RAISE EXCEPTION 'pg-test: % refused', TG_TABLE_NAME;
        END IF;
        RETURN NEW;
      END; $$
    """)
  )
  for table, operation in (*((table, "INSERT") for table in EVENT_TABLES), ("invoice_inbox_items", "UPDATE")):
    await session.execute(text(f"CREATE TRIGGER pg_test_ledger_refuse BEFORE {operation} ON {table} FOR EACH ROW EXECUTE FUNCTION pg_test_ledger_refuse()"))

  if payroll_parity._is_stub(commit_scope.run_in_operation_commit):
    monkeypatch.setattr(commit_scope, "run_in_operation_commit", payroll_parity.run_in_operation_commit)
    monkeypatch.setattr(commit_scope, "committing_operation_id", payroll_parity._committing.get)
  fake_if_stubbed(monkeypatch, agent, "commit_pending_operation", commit_pending_operation)

  async def fresh(*_: Any, **__: Any) -> None:
    """The reopen gate reads the TIC snapshot the flow writes; nothing is fetched."""

  monkeypatch.setattr(agent, "ensure_tic_snapshot", fresh)
  return session


@pytest.fixture
def seeded(db: AsyncSession, client: httpx.AsyncClient, user: User) -> Callable[[], Awaitable[Seed]]:
  """A freshly seeded company, the test user's active one."""

  async def seed() -> Seed:
    company_id = await make_company(db, user)
    owner = {"user_id": user.id, "company_id": company_id}
    await insert_row(db, "company_settings", {**owner, "entity_type": "aktiebolag", "accounting_method": "accrual", "vat_registered": True})
    period_2026 = await insert_fiscal_period(db, user.id, company_id)
    period_2025 = await insert_fiscal_period(db, user.id, company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
    cash_account_id = await insert_cash_account(db, company_id, "1930", is_primary=True)
    return Seed(db, client, user.id, company_id, period_2026, period_2025, cash_account_id)

  return seed


@pytest.fixture
def posting_events(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
  """vi.stubEnv('POSTING_EVENTS', mode)."""
  return lambda mode: monkeypatch.setattr(settings, "POSTING_EVENTS", mode)


@dataclass
class Doors:
  """One door each, on records prepared beforehand (their own verifikat drawn before the doors run)."""

  seed: Seed
  number: int
  reversed: list[str] = field(default_factory=list)
  corrected: list[str] = field(default_factory=list)
  moved: str = ""
  hosting: str = ""
  paid: str = ""
  transaction: str = ""

  # The doors `run` runs, and the verifikat they write when nothing refuses (a rättelse writes two).
  COUNT = 13
  VOUCHERS = 18

  def date(self, month: str, year: int = 2026) -> str:
    return f"{year}-{month}-{self.number:02d}"

  async def prepare(self) -> "Doors":
    async def entry(month: str, description: str, entries: Rows) -> str:
      return await post_setup_entry(self.seed, self.date(month), f"{description} {self.number}", entries)

    self.reversed = [await entry("03", f"Felbokning {x}", OFFICE) for x in "abc"]
    self.corrected = [await entry("04", f"Rättas {x}", OFFICE) for x in "abc"]
    self.moved = await entry("05", "Flyttas", [("5010", 800, 0), ("1930", 0, 800)])
    self.hosting = await entry("06", "Hosting EU", [("6540", 1000, 0), ("2440", 0, 1000), ("2645", 250, 0), ("2614", 0, 250)])
    self.paid = await entry("07", "Betalning", [("2440", 500, 0), ("1930", 0, 500)])
    self.transaction = await bank_row(self.seed, self.date("07"), f"Betalning {self.number}", -505)
    return self

  async def run(self) -> list[Door]:
    seed = self.seed

    def body(description: str) -> dict[str, Any]:
      return voucher(seed, self.date("08"), f"{description} {self.number}", lines(SCREEN))

    async def approved(operation_type: str, params: dict[str, Any]) -> Door:
      return (await approve(seed, operation_type, params))[1]

    return [
      await post(seed, JOURNAL, body("Verifikat")),
      await form_draft(seed, body("Utkast")),
      await v1_draft_then_commit(seed, body("API-utkast")),
      await approved("create_voucher", body("Agentens verifikat")),
      await post(seed, f"{JOURNAL}/{self.reversed[0]}/reverse"),
      await as_api_key(seed, lambda: reverse_entry(seed.ctx, self.reversed[1])),
      await approved("reverse_entry", {"entry_id": self.reversed[2]}),
      await post(seed, f"{JOURNAL}/{self.corrected[0]}/correct", {"lines": lines(SCREEN)}),
      await as_api_key(seed, lambda: correct_entry(seed.ctx, self.corrected[1], lines(SCREEN))),
      await approved("correct_entry", {"entry_id": self.corrected[2], "lines": lines(SCREEN)}),
      await post(seed, f"{JOURNAL}/{self.moved}/recordate", {"new_entry_date": self.date("05", 2025)}),
      await fix_basis(seed, self.hosting),
      await book_residual(seed, self.paid, self.transaction),
    ]


# ── the tests ────────────────────────────────────────────────────────────────────────────────────────────────────────


class TestPostingParityLedger:
  async def test_books_the_flows_exactly_as_before_the_move_with_posting_events_off(
    self, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    assert (await run_flows(await seeded())).recorded == fixture()[0]

  async def test_off_writes_no_business_event(self, db: AsyncSession, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    seed = await seeded()
    run = await run_flows(seed)
    for company_id in {seed.company_id, *(records.company_id for _, records, _ in run.posted if records.company_id)}:
      assert await event_links(db, company_id) == []

  async def test_books_the_same_verifikat_with_shadow_and_links_exactly_one_event_to_every_verifikat_a_door_wrote(
    self, db: AsyncSession, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    off = await run_flows(await seeded())
    posting_events("shadow")
    seed = await seeded()
    shadow = await run_flows(seed)
    assert shadow.recorded == off.recorded
    assert shadow.recorded == fixture()[0]

    # Every verifikat the moved doors wrote has exactly one link, and no event dangles or is linked to anything else.
    companies = [seed.company_id, *(records.company_id for _, records, _ in shadow.posted if records.company_id)]
    links = [link for company_id in companies for link in await event_links(db, company_id)]
    written = {entry_id: source for _, _, entries in shadow.posted for entry_id, source in entries.items()}
    assert Counter(link["journal_entry_id"] for link in links) == Counter(written.keys())
    # Each event names the actor its verifikat names.
    actors = {
      found["id"]: found["committed_actor_type"]
      for found in await rows(db, "SELECT id::text AS id, committed_actor_type FROM journal_entries WHERE id = ANY(CAST(:ids AS uuid[]))", ids=list(written))
    }
    assert {link["journal_entry_id"]: link["actor_type"] for link in links} == actors
    assert set(actors.values()) == {"user", "api_key"}
    today = await scalar(db, "SELECT (now() AT TIME ZONE 'Europe/Stockholm')::date::text")

    for flow, records, entries in shadow.posted:
      mine = [link for link in links if link["journal_entry_id"] in entries]
      assert sorted((link["kind"], link["role"], entries[link["journal_entry_id"]]) for link in mine) == sorted(
        (expected.kind, expected.role, expected.entry) for expected in flow.events
      ), flow.name
      for expected in flow.events:
        subjects = {
          None: (None, None),
          "entry": ("journal_entry", records.entry),
          "inbox": ("inbox_item", records.inbox),
          "transaction": ("transaction", records.transaction),
          "period": ("fiscal_period", records.period),
        }
        subject_type, subject_id = subjects[expected.subject]
        for link in (x for x in mine if x["kind"] == expected.kind and entries[x["journal_entry_id"]] == expected.entry):
          label = f"{flow.name}: {expected.kind}"
          columns = {
            "occurred_on": expected.occurred_on or today,
            "subject_type": subject_type,
            "subject_id": subject_id,
            "category": expected.category,
            "party_type": None,
            "jurisdiction": "SE",
            "amount": expected.amount,
            "pending_operation_id": records.operation if expected.staged else None,
          }
          assert {key: link[key] for key in columns} == columns, label
          assert link["entry_status"] in LIVE, label
          evidence = {
            "link_basis": expected.link_basis,
            "link_evidence": {"pending_operation_id": records.operation} if expected.staged else None,
            "direction": expected.direction,
            "inbox_item_id": records.inbox if expected.inbox_evidence else None,
            "document_id": records.document if expected.inbox_evidence else None,
          }
          assert {key: link["evidence"].get(key) for key in evidence} == evidence, label
          if expected.mapping_source:
            assert (link["mapping_version"] or "").startswith(f"{expected.mapping_source}@"), f"{label}: {link['mapping_version']}"
          else:
            assert link["mapping_version"] is None, label

  async def test_shadow_posts_through_a_failed_event_or_link_write_and_strict_stops_every_door_before_a_voucher_number_is_drawn(
    self, db: AsyncSession, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]
  ) -> None:
    seed = await seeded()

    async def drawn_numbers() -> int:
      return await last_voucher_number(db, seed.company_id)

    async def written_since(before: Mapping[str, str]) -> set[str]:
      return (await source_types(db, seed.company_id)).keys() - before.keys()

    number = 0
    for table in EVENT_TABLES:
      # Shadow: every door books, without the event (or its link).
      posting_events("shadow")
      doors = await Doors(seed, number := number + 1).prepare()
      before, drawn = await source_types(db, seed.company_id), await drawn_numbers()
      async with refusing(db, table):
        answers = await doors.run()
      assert [answer.status for answer in answers] == [200] * Doors.COUNT, (table, answers)
      written = await written_since(before)
      assert len(written) == Doors.VOUCHERS, table
      counts = await link_counts(db, seed.company_id)
      assert {counts[entry_id] for entry_id in written} == {0}, table
      assert await drawn_numbers() == drawn + Doors.VOUCHERS, table

      # Strict: each door stops before a voucher number is drawn.
      doors = await Doors(seed, number := number + 1).prepare()
      before = await source_types(db, seed.company_id)
      posting_events("strict")
      drawn = await drawn_numbers()
      async with refusing(db, table):
        for index, answer in enumerate(await doors.run()):
          assert answer.status >= 400, (table, index, answer)
      assert await drawn_numbers() == drawn, table
      # Nothing reached the books, and the originals stay posted: no storno or rättelse half done.
      written = list(await written_since(before))
      live = await rows(db, "SELECT id FROM journal_entries WHERE id = ANY(CAST(:ids AS uuid[])) AND status <> 'cancelled'", ids=written)
      assert live == [], table
      originals = [*doors.reversed, *doors.corrected, doors.moved, doors.hosting, doors.paid]
      states = await rows(db, "SELECT DISTINCT status, reversed_by_id FROM journal_entries WHERE id = ANY(CAST(:ids AS uuid[]))", ids=originals)
      assert states == [{"status": "posted", "reversed_by_id": None}], table

    # With nothing refused, strict books every door with its event, the next numbers in each series: none of the refusals
    # above left a gap.
    posting_events("shadow")
    doors = await Doors(seed, number + 1).prepare()
    before = await source_types(db, seed.company_id)
    posting_events("strict")
    drawn = await drawn_numbers()
    answers = await doors.run()
    assert [answer.status for answer in answers] == [200] * Doors.COUNT, answers
    assert await drawn_numbers() == drawn + Doors.VOUCHERS
    written = await written_since(before)
    assert len(written) == Doors.VOUCHERS
    counts = await link_counts(db, seed.company_id)
    assert {counts[entry_id] for entry_id in written} == {1}
    await assert_no_voucher_gaps(seed)

  async def test_strict_mid_correction_a_correction_link_refused_after_the_storno_is_numbered_cancels_the_draft_and_the_posted_storno(
    self, db: AsyncSession, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None]
  ) -> None:
    seed = await seeded()
    posting_events("strict")
    original = await post_setup_entry(seed, "2026-09-10", "Kontorsmaterial", OFFICE)
    before = await source_types(db, seed.company_id)
    drawn = await last_voucher_number(db, seed.company_id)
    async with refusing(db, "business_event_entries", "correction"):
      answer = await post(seed, f"{JOURNAL}/{original}/correct", {"lines": lines(SCREEN)})
    assert answer.status >= 400, answer
    # The storno drew its number before the corrected verifikat was drafted; it is cancelled and keeps that number, the
    # corrected draft never drew one, and the original stays posted.
    assert await last_voucher_number(db, seed.company_id) == drawn + 1
    written = list((await source_types(db, seed.company_id)).keys() - before.keys())
    found = await rows(
      db, "SELECT source_type, status, voucher_number FROM journal_entries WHERE id = ANY(CAST(:ids AS uuid[])) ORDER BY source_type", ids=written
    )
    assert found == [
      {"source_type": "correction", "status": "cancelled", "voucher_number": 0},
      {"source_type": "storno", "status": "cancelled", "voucher_number": drawn + 1},
    ]
    assert await scalar(db, "SELECT status FROM journal_entries WHERE id = CAST(:i AS uuid)", i=original) == "posted"
    # The storno's link was written (role reversal), the correction's refused.
    counts = await link_counts(db, seed.company_id)
    assert sorted(counts[entry_id] for entry_id in written) == [0, 1]
    await assert_no_voucher_gaps(seed)

  @pytest.mark.parametrize("mode", ["shadow", "strict"])
  async def test_the_reopen_shadow_books_through_a_refused_event_and_strict_stops_before_the_first_number(
    self, db: AsyncSession, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None], mode: str
  ) -> None:
    """The database half opens the year either way; the stornos follow only under shadow."""
    posting_events(mode)
    seed = await seeded()
    async with refusing(db, "business_events"):
      answer, records = await reopen_closed_year(seed)
    assert records.company_id is not None
    written = [entry_id for entry_id in await source_types(db, records.company_id) if entry_id not in records.setup]
    if mode == "shadow":
      assert answer.status == 200, answer
      assert len(written) == 3
    else:
      assert answer.status == 500, answer
      assert "FISCAL_YEAR_REOPEN_INCOMPLETE" in answer.body
      assert await rows(db, "SELECT id FROM journal_entries WHERE id = ANY(CAST(:ids AS uuid[])) AND status <> 'cancelled'", ids=written) == []
      assert await last_voucher_number(db, records.company_id) == 0


@pytest.mark.needs_stub(SANDBOX)
class TestPostingParitySandboxSeed:
  """The sandbox half of the TS cases, over the route onboarding.api.01 ports. The visitor's anonymous session, the seed's
  rate limit, agent profile, personnummer key, tax tables and payroll configuration are set up here with it."""

  @pytest.mark.parametrize("mode", ["off", "shadow"])
  async def test_books_the_seed_as_before_the_move_and_under_shadow_links_one_ledger_system_event_to_each_verifikat(
    self, db: AsyncSession, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None], mode: str
  ) -> None:
    posting_events(mode)
    answer, company_id = await seed_sandbox(await seeded())
    answer.ok()
    written = await source_types(db, company_id)
    assert await dump(db, company_id, list(written)) == fixture()[1]["entries"]
    links = await event_links(db, company_id)
    if mode == "off":
      assert links == []
      return
    assert Counter(link["journal_entry_id"] for link in links) == Counter(written.keys())
    dates = {
      found["id"]: found["d"]
      for found in await rows(db, "SELECT id::text AS id, entry_date::text AS d FROM journal_entries WHERE company_id = :c", c=company_id)
    }
    for link in links:
      columns = {
        "kind": "ledger.system",
        "role": "produced",
        "occurred_on": dates[link["journal_entry_id"]],
        "subject_type": None,
        "category": None,
        "amount": None,
        "mapping_version": None,
        "pending_operation_id": None,
      }
      assert {key: link[key] for key in columns} == columns
      assert link["evidence"]["link_basis"] == "system_derived"

  @pytest.mark.parametrize("mode", ["shadow", "strict"])
  async def test_shadow_seeds_through_a_refused_event_and_strict_fails_before_the_first_number(
    self, db: AsyncSession, seeded: Callable[[], Awaitable[Seed]], posting_events: Callable[[str], None], mode: str
  ) -> None:
    posting_events(mode)
    seed = await seeded()
    async with refusing(db, "business_events"):
      answer, company_id = await seed_sandbox(seed)
    posted = await rows(db, "SELECT id FROM journal_entries WHERE company_id = :c AND status <> 'cancelled'", c=company_id)
    if mode == "shadow":
      assert answer.status == 200, answer
      assert len(posted) == 29
    else:
      assert answer.status == 500, answer
      assert await scalar(db, "SELECT status FROM sandbox_seed_attempts WHERE company_id = :c", c=company_id) == "failed"
      assert posted == []
      assert await last_voucher_number(db, company_id) == 0
