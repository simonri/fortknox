"""Port of tests/pg/posting-parity-supplier-invoices.pg.test.ts: the posting port, step 2d. Booking output does not change
when the supplier invoice registration, booking and crediting move onto the port.

Each producer is driven through its real door on a freshly seeded company: create_supplier_invoice (a domestic invoice
with its underlag, an EU supplier's EUR invoice under reverse charge, one inside a staged operation's approval, and one
whose invoice link fails, so its registration is reversed), book_supplier_invoice (the deferred Bokför step),
convert_inbox_item_to_supplier_invoice (an inbox item converted with its underlag, and a staged conversion approved),
credit_supplier_invoice (a credit on the credit note's own date, a credit note from the inbox approved from a staged
operation, and a credit whose credit note link fails, so the credit verifikat is reversed) and uncredit_supplier_invoice
(a credit undone with a storno). Every verifikat a flow writes is dumped normalised together with the supplier invoices,
the underlag links and the inbox items, and compared with the committed fixture
(tests/fixtures/posting-parity-supplier-invoices.fixture.json), taken before these producers went through the port. With
POSTING_EVENTS=shadow the dump is the same and every verifikat has exactly one event. A failed event or link write still
posts under shadow; under strict each door stops before a voucher number is drawn, and no gap is left.

The TS's PostgREST shim and its grammar assertion have no counterpart: the doors run on the test's session. Amounts are
dumped through trim_scale (numeric '1000.0' and '1000' are the same amount). The refusing triggers stand from the start
and are switched on by a session setting, where the TS created and dropped them: one transaction holds both the DDL and
the postings. While agent's commit scope and commit_pending_operation are stubs, a stand-in scope and a stand-in approval
run the same two purchasing doors on the staged params.
"""

import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.accounts import account_backfill
from api.accounts.account_backfill import backfill_standard_bas_accounts
from api.agent import commit_scope
from api.agent import service as agent
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.journal_rpc import detect_voucher_gaps
from api.common.api_schemas.purchasing import CreateSupplierInvoiceSchema
from api.documents import inbox_convert
from api.settings import settings
from api.supplier_invoices.book_service import book_supplier_invoice
from api.supplier_invoices.create import CreateSupplierInvoiceResult, create_supplier_invoice
from api.supplier_invoices.credit import credit_supplier_invoice
from api.supplier_invoices.manage import uncredit_supplier_invoice
from api.tests.bookkeeping.test_pg_posting_parity_accruals import event_links, last_voucher_number, link_counts, rows
from api.tests.fixtures.payroll import insert_row
from api.tests.fixtures.pg import scalar, seed_company
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.salary import test_pg_posting_parity_payroll as payroll_parity
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-supplier-invoices.fixture.json"
USER = CommitActor(type="user")
STAGED = "agent_proposed_user_approved"
LIVE = ("draft", "posted", "reversed")
log = structlog.get_logger()

# api.documents.inbox_convert is still the previous pin's port, which stamps no link basis on the underlag it files or on
# its business event. agent.api.20's port of src/lib/operations/inbox-convert.ts does (FOLLOWUPS): empty this set then,
# and the fixture and the flows' events below hold as Accounted recorded them.
UNSTAMPED_BY_CONVERT: set[str] = {"inkorg-1005.pdf", "inkorg-1006.pdf"}

type EventTable = Literal["business_events", "business_event_entries"]
EVENT_TABLES: tuple[EventTable, ...] = ("business_events", "business_event_entries")


@dataclass(frozen=True)
class Seed:
  """An aktiebolag under faktureringsmetoden, VAT-registered, with a Swedish and an EU supplier."""

  session: AsyncSession
  user_id: UUID
  company_id: UUID
  fiscal_period_id: UUID
  domestic: str
  eu: str

  @property
  def ctx(self) -> OperationContext:
    return OperationContext(self.session, self.company_id, self.user_id, log)


@dataclass(frozen=True)
class Posted:
  """What a flow wrote: the supplier invoices (and credit notes) it is about, its underlag and inbox items."""

  invoice_ids: list[str]
  document_ids: list[str] = field(default_factory=list)
  inbox_item_ids: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ExpectedEvent:
  """One business event shadow mode records for a flow, and the source type of the one verifikat it is linked to.
  `occurred_on`: 'today' for a storno, dated the day it is made. `subject`, `document` and `inbox` index the flow's
  invoice_ids, document_ids and inbox_item_ids. `vat` is the moms the invoice states, in SEK, at 25 %."""

  kind: str
  occurred_on: str
  entry: Literal["supplier_invoice_registered", "supplier_credit_note", "storno"]
  subject: int = 0
  role: Literal["produced", "reversal"] = "produced"
  party: Literal["domestic", "eu"] | None = "domestic"
  currency: str | None = "SEK"
  amount: int | None = 1500
  amount_sek: int | None = 1500
  vat: int | None = 300
  document: int | None = None
  inbox: int | None = None
  link_basis: str | None = "user_created"
  mapping_source: str | None = "se.supplier-invoice-lines"


@dataclass(frozen=True)
class Flow:
  """One scripted booking through a real door."""

  name: str
  run: Callable[[Seed], Awaitable[Posted]]
  events: tuple[ExpectedEvent, ...]


def registered(occurred_on: str, **changes: Any) -> ExpectedEvent:
  """A domestic invoice at 25 %: 1 200 net, 300 moms."""
  return replace(ExpectedEvent("purchase.registered", occurred_on, "supplier_invoice_registered"), **changes)


def credited(occurred_on: str, **changes: Any) -> ExpectedEvent:
  return replace(ExpectedEvent("purchase.credited", occurred_on, "supplier_credit_note", subject=1), **changes)


def storno(subject: int, link_basis: str) -> ExpectedEvent:
  return ExpectedEvent(
    "ledger.storno",
    "today",
    "storno",
    subject,
    "reversal",
    party=None,
    currency=None,
    amount=None,
    amount_sek=None,
    vat=None,
    link_basis=link_basis,
    mapping_source=None,
  )


async def insert_document(seed: Seed, file_name: str) -> str:
  """An underlag in the archive, not yet linked to anything."""
  document_id = uuid4()
  await insert_row(
    seed.session,
    "document_attachments",
    {
      "id": document_id,
      "company_id": seed.company_id,
      "user_id": seed.user_id,
      "storage_path": f"{seed.company_id}/{file_name}",
      "file_name": file_name,
      "sha256_hash": f"sha-{file_name}",
      "mime_type": "application/pdf",
    },
  )
  return str(document_id)


async def insert_inbox_item(seed: Seed, document_id: str, extracted: dict[str, Any]) -> str:
  """An inbox item from the domestic supplier holding an underlag, as the upload leaves it."""
  item_id = uuid4()
  await seed.session.execute(
    text("""
      INSERT INTO invoice_inbox_items (id, company_id, user_id, document_id, extracted_data, matched_supplier_id)
      VALUES (:id, :c, :u, CAST(:d AS uuid), CAST(:extracted AS jsonb), CAST(:s AS uuid))
    """),
    {"id": item_id, "c": seed.company_id, "u": seed.user_id, "d": document_id, "extracted": json.dumps(extracted), "s": seed.domestic},
  )
  return str(item_id)


async def approve(seed: Seed, operation_type: str, params: dict[str, Any]) -> dict[str, Any]:
  """Stage the operation and approve it as a person does."""
  [operation] = await rows(
    seed.session,
    """
    INSERT INTO pending_operations (user_id, company_id, operation_type, title, params)
    VALUES (:u, :c, :t, :t, CAST(:params AS jsonb)) RETURNING *
    """,
    u=seed.user_id,
    c=seed.company_id,
    t=operation_type,
    params=json.dumps(params),
  )
  result = await agent.commit_pending_operation(seed.session, seed.user_id, seed.company_id, operation, commit_method="user_accept", actor={"type": "user"})
  assert result["status"] == "committed", result
  return result.get("data") or {}


def domestic_invoice(seed: Seed, number: str, invoice_date: str, **extra: Any) -> dict[str, Any]:
  """A domestic invoice at 25 %: 1 000 on förbrukningsinventarier and 200 on kontorsmaterial."""
  return {
    "supplier_id": seed.domestic,
    "supplier_invoice_number": number,
    "invoice_date": invoice_date,
    "due_date": "2026-12-31",
    "items": [
      {"description": "Skärmar", "amount": 1000, "account_number": "5410", "vat_rate": 0.25},
      {"description": "Pärmar", "amount": 200, "account_number": "6110", "vat_rate": 0.25},
    ],
    **extra,
  }


async def try_create(seed: Seed, body: dict[str, Any]) -> CreateSupplierInvoiceResult:
  return await create_supplier_invoice(seed.session, seed.company_id, seed.user_id, log, body)


async def create(seed: Seed, body: dict[str, Any]) -> str:
  result = await try_create(seed, body)
  assert result.ok, result
  assert result.invoice is not None
  return str(result.invoice["id"])


async def create_deferred(seed: Seed, body: dict[str, Any]) -> str:
  """Registered while the company defers its booking: no verifikat yet."""
  await set_deferred(seed, True)
  try:
    return await create(seed, body)
  finally:
    await set_deferred(seed, False)


async def set_deferred(seed: Seed, deferred: bool) -> None:
  await seed.session.execute(
    text("UPDATE company_settings SET defer_invoice_booking = :deferred WHERE company_id = :c"), {"deferred": deferred, "c": seed.company_id}
  )


async def convert(seed: Seed, item_id: str, body: dict[str, Any]) -> inbox_convert.ConvertOutcome:
  ctx = inbox_convert.OperationContext(seed.session, seed.company_id, seed.user_id, log)
  return await inbox_convert.convert_inbox_item_to_supplier_invoice(ctx, item_id, CreateSupplierInvoiceSchema.model_validate(body))


def done(outcome: OperationOutcome | inbox_convert.ConvertOutcome) -> Any:
  assert outcome.ok, outcome
  assert not outcome.dry_run
  return outcome.data


async def credit(seed: Seed, invoice_id: str, input_: dict[str, Any]) -> str:
  return str(done(await credit_supplier_invoice(seed.ctx, invoice_id, input_))["credit_note"]["id"])


async def credit_note_of(seed: Seed, invoice_id: str) -> str:
  return await scalar(seed.session, "SELECT id::text FROM supplier_invoices WHERE credited_invoice_id = CAST(:id AS uuid) AND is_credit_note", id=invoice_id)


async def invoice_row(seed: Seed, number: str) -> dict[str, Any] | None:
  """The supplier invoice row by number, as the doors left it."""
  found = await rows(
    seed.session,
    """
    SELECT id::text AS id, status, registration_journal_entry_id::text AS registration_journal_entry_id
      FROM supplier_invoices WHERE company_id = :c AND supplier_invoice_number = :n
    """,
    c=seed.company_id,
    n=number,
  )
  return found[0] if found else None


async def registration_of(seed: Seed, number: str) -> str | None:
  row = await invoice_row(seed, number)
  return row["registration_journal_entry_id"] if row else None


@asynccontextmanager
async def refusing(
  session: AsyncSession, setting: Literal["invoice_link", "business_events", "business_event_entries"], value: str = "on"
) -> AsyncIterator[None]:
  """While the block runs the database refuses every insert into the event table, or (invoice_link) to point the supplier
  invoice with the number `value` at its verifikat."""
  statement = text("SELECT set_config(:name, :value, false)")
  await session.execute(statement, {"name": f"pgtest.refuse_{setting}", "value": value})
  try:
    yield
  finally:
    await session.execute(statement, {"name": f"pgtest.refuse_{setting}", "value": ""})


async def _domestic(seed: Seed) -> Posted:
  document_id = await insert_document(seed, "faktura-1001.pdf")
  return Posted([await create(seed, domestic_invoice(seed, "F-1001", "2026-03-04", document_id=document_id))], [document_id])


async def _eu(seed: Seed) -> Posted:
  body = {
    "supplier_id": seed.eu,
    "supplier_invoice_number": "EU-2026-17",
    "invoice_date": "2026-03-10",
    "due_date": "2026-04-09",
    "currency": "EUR",
    "exchange_rate": 11.5,
    "items": [
      {"description": "Hosting", "amount": 150, "account_number": "6540", "vat_rate": 0, "reverse_charge_rate": 0.25},
      {"description": "Support", "amount": 50, "account_number": "6550", "vat_rate": 0},
    ],
  }
  return Posted([await create(seed, body)])


async def _staged_registration(seed: Seed) -> Posted:
  invoice = domestic_invoice(seed, "F-1003", "2026-03-16")
  return Posted([await commit_scope.run_in_operation_commit(str(uuid4()), lambda: create(seed, invoice))])


async def _deferred(seed: Seed) -> Posted:
  document_id = await insert_document(seed, "faktura-1004.pdf")
  invoice_id = await create_deferred(seed, domestic_invoice(seed, "F-1004", "2026-04-02", document_id=document_id))
  done(await book_supplier_invoice(seed.ctx, invoice_id))
  return Posted([invoice_id], [document_id])


async def _converted(seed: Seed) -> Posted:
  document_id = await insert_document(seed, "inkorg-1005.pdf")
  item_id = await insert_inbox_item(seed, document_id, {"documentKind": "supplier_invoice"})
  converted = done(await convert(seed, item_id, domestic_invoice(seed, "F-1005", "2026-04-14")))
  return Posted([str(converted["invoice"]["id"])], [document_id], [item_id])


async def _staged_conversion(seed: Seed) -> Posted:
  document_id = await insert_document(seed, "inkorg-1006.pdf")
  item_id = await insert_inbox_item(seed, document_id, {"documentKind": "supplier_invoice"})
  line = {
    "description": "Konsulttimmar",
    "quantity": 4,
    "unit_price": 950,
    "line_total": 3800,
    "account_number": "6550",
    "vat_rate": 0.25,
    "vat_amount": 950,
  }
  params = {
    "inbox_item_id": item_id,
    "supplier_id": seed.domestic,
    "document_id": document_id,
    "supplier_invoice_number": "F-1006",
    "invoice_date": "2026-04-20",
    "due_date": "2026-05-20",
    "currency": "SEK",
    "vat_treatment": "standard_25",
    "items": [line],
    "subtotal": 3800,
    "vat_amount": 950,
    "total": 4750,
  }
  data = await approve(seed, "create_supplier_invoice_from_inbox", params)
  return Posted([str(data["supplier_invoice_id"])], [document_id], [item_id])


async def _credited(seed: Seed) -> Posted:
  invoice_id = await create(seed, domestic_invoice(seed, "F-1007", "2026-05-04"))
  return Posted([invoice_id, await credit(seed, invoice_id, {"credit_date": "2026-05-20", "supplier_credit_note_number": "KF-1007"})])


async def _staged_credit(seed: Seed) -> Posted:
  invoice_id = await create(seed, domestic_invoice(seed, "F-1008", "2026-06-01"))
  document_id = await insert_document(seed, "kredit-1008.pdf")
  reading = {
    "documentKind": "credit_note",
    "invoice": {"invoiceNumber": "KF-1008", "invoiceDate": "2026-06-12", "currency": "SEK", "creditedInvoiceNumber": "F-1008"},
    "totals": {"total": 1500},
  }
  item_id = await insert_inbox_item(seed, document_id, reading)
  await approve(seed, "credit_supplier_invoice", {"supplier_invoice_id": invoice_id, "inbox_item_id": item_id})
  return Posted([invoice_id, await credit_note_of(seed, invoice_id)], [document_id], [item_id])


async def _uncredited(seed: Seed) -> Posted:
  invoice_id = await create(seed, domestic_invoice(seed, "F-1009", "2026-06-08"))
  credit_note_id = await credit(seed, invoice_id, {"credit_date": "2026-06-15", "supplier_credit_note_number": "KF-1009"})
  done(await uncredit_supplier_invoice(seed.ctx, invoice_id))
  return Posted([invoice_id, credit_note_id])


async def _registration_link_fails(seed: Seed) -> Posted:
  async with refusing(seed.session, "invoice_link", "F-1010"):
    result = await try_create(seed, domestic_invoice(seed, "F-1010", "2026-07-01"))
  assert (result.ok, result.code) == (False, "SI_CREATE_FAILED")
  assert result.details["step"] == "registration_journal_entry_link"
  kept = await invoice_row(seed, "F-1010")
  assert kept is not None
  return Posted([kept["id"]])


async def _credit_link_fails(seed: Seed) -> Posted:
  invoice_id = await create(seed, domestic_invoice(seed, "F-1011", "2026-07-06"))
  async with refusing(seed.session, "invoice_link", "KF-1011"):
    result = await credit_supplier_invoice(seed.ctx, invoice_id, {"credit_date": "2026-07-20", "supplier_credit_note_number": "KF-1011"})
  assert (result.ok, result.code) == (False, "SI_CREDIT_FAILED")
  assert result.details["step"] == "credit_journal_entry_link"
  return Posted([invoice_id, await credit_note_of(seed, invoice_id)])


FLOWS = [
  Flow(
    "registration: a domestic invoice at 25 % with its underlag posts its registration verifikat",
    _domestic,
    (registered("2026-03-04", document=0),),
  ),
  Flow(
    "registration: an EU supplier invoice in EUR under reverse charge self-assesses its moms",
    _eu,
    # Omvänd skattskyldighet: the invoice states no moms; the self-assessed pair stays in the lines.
    (registered("2026-03-10", party="eu", currency="EUR", amount=200, amount_sek=2300, vat=None),),
  ),
  Flow(
    "registration: an invoice registered inside a staged operation's approval",
    _staged_registration,
    (registered("2026-03-16", link_basis=STAGED),),
  ),
  Flow(
    "booking: an invoice registered without a verifikat is booked by the deferred Bokför step",
    _deferred,
    (registered("2026-04-02", document=0),),
  ),
  Flow(
    "inbox: an inbox item converted to a supplier invoice with its underlag",
    _converted,
    (registered("2026-04-14", document=0, inbox=0),),
  ),
  Flow(
    "inbox: a staged conversion of an inbox item approved",
    _staged_conversion,
    (registered("2026-04-20", amount=4750, amount_sek=4750, vat=950, document=0, inbox=0, link_basis=STAGED),),
  ),
  Flow(
    "credit: a registered invoice credited on the credit note's own date",
    _credited,
    (registered("2026-05-04"), credited("2026-05-20")),
  ),
  Flow(
    "credit: a credit note from the inbox, approved from a staged operation",
    _staged_credit,
    (registered("2026-06-01"), credited("2026-06-12", document=0, inbox=0, link_basis=STAGED)),
  ),
  Flow(
    "uncredit: a credit undone with a storno of the credit verifikat",
    _uncredited,
    (registered("2026-06-08"), credited("2026-06-15"), storno(1, "user_created")),
  ),
  Flow(
    "registration whose invoice link fails: the registration is reversed and the invoice kept as reversed",
    _registration_link_fails,
    (registered("2026-07-01"), storno(0, "system_derived")),
  ),
  Flow(
    "credit whose credit note link fails: the credit verifikat is reversed and the credit note kept as reversed",
    _credit_link_fails,
    (registered("2026-07-06"), credited("2026-07-20"), storno(1, "system_derived")),
  ),
]


def fixture() -> dict[str, Any]:
  recorded = json.loads(FIXTURE.read_text(encoding="utf-8"))
  for document in recorded["register"]["documents"]:
    if document["file_name"] in UNSTAMPED_BY_CONVERT:
      document["link_basis"] = None
  return recorded


def recorded_event(flow: Flow, expected: ExpectedEvent) -> ExpectedEvent:
  """The event as shadow mode records it today: the conversion's names neither its link basis nor the inbox item."""
  return replace(expected, link_basis=None, inbox=None) if flow.run in (_converted, _staged_conversion) and UNSTAMPED_BY_CONVERT else expected


async def dump_entries(session: AsyncSession, company_id: UUID, entry_ids: list[str]) -> list[dict[str, Any]]:
  """The verifikat a flow wrote, in series and number order, normalised: no ids, no timestamps. A storno lists its
  original's lines in the order reverse_entry reads them back, so lines are compared in account, amount, text and dimension
  order."""
  return await rows(
    session,
    """
    SELECT je.voucher_series, je.voucher_number, je.entry_date::text AS entry_date, je.description, je.source_type, je.status, je.notes,
           coalesce((
             SELECT jsonb_agg(jsonb_build_object(
                      'account_number', l.account_number,
                      'debit_amount', trim_scale(l.debit_amount)::text,
                      'credit_amount', trim_scale(l.credit_amount)::text,
                      'currency', l.currency,
                      'amount_in_currency', trim_scale(l.amount_in_currency)::text,
                      'exchange_rate', trim_scale(l.exchange_rate)::text,
                      'line_description', l.line_description,
                      'tax_code', l.tax_code,
                      'dimensions', l.dimensions,
                      'sort_order', NULL)
                    ORDER BY l.account_number, l.debit_amount, l.credit_amount, l.line_description, l.dimensions::text)
               FROM journal_entry_lines l
              WHERE l.journal_entry_id = je.id
           ), '[]'::jsonb) AS lines
      FROM journal_entries je
     WHERE je.company_id = :c AND je.id = ANY(CAST(:ids AS uuid[]))
     ORDER BY je.voucher_series, je.voucher_number NULLS LAST, je.entry_date, je.created_at
    """,
    c=company_id,
    ids=entry_ids,
  )


async def register_of(seed: Seed) -> dict[str, Any]:
  """The supplier invoices, underlag and inbox items, which the doors write with the verifikat."""
  return {
    "invoices": await rows(
      seed.session,
      """
      SELECT si.supplier_invoice_number, si.arrival_number, si.status, si.is_credit_note, o.supplier_invoice_number AS credits,
             si.invoice_date::text AS invoice_date, si.currency, trim_scale(si.exchange_rate)::text AS exchange_rate,
             si.vat_treatment, si.reverse_charge, trim_scale(si.subtotal)::text AS subtotal,
             trim_scale(si.vat_amount)::text AS vat_amount, trim_scale(si.total)::text AS total,
             trim_scale(si.total_sek)::text AS total_sek, trim_scale(si.vat_amount_sek)::text AS vat_amount_sek,
             trim_scale(si.remaining_amount)::text AS remaining_amount,
             je.voucher_series AS registration_series, je.voucher_number AS registration_voucher, je.status AS registration_status,
             d.file_name AS document
        FROM supplier_invoices si
        LEFT JOIN supplier_invoices o ON o.id = si.credited_invoice_id
        LEFT JOIN journal_entries je ON je.id = si.registration_journal_entry_id
        LEFT JOIN document_attachments d ON d.id = si.document_id
       WHERE si.company_id = :c
       ORDER BY si.arrival_number
      """,
      c=seed.company_id,
    ),
    "documents": await rows(
      seed.session,
      """
      SELECT d.file_name, je.voucher_series, je.voucher_number, d.link_basis
        FROM document_attachments d
        LEFT JOIN journal_entries je ON je.id = d.journal_entry_id
       WHERE d.company_id = :c
       ORDER BY d.file_name
      """,
      c=seed.company_id,
    ),
    "inbox": await rows(
      seed.session,
      """
      SELECT d.file_name, si.supplier_invoice_number AS converted_to
        FROM invoice_inbox_items i
        LEFT JOIN document_attachments d ON d.id = i.document_id
        LEFT JOIN supplier_invoices si ON si.id = i.created_supplier_invoice_id
       WHERE i.company_id = :c
       ORDER BY d.file_name
      """,
      c=seed.company_id,
    ),
  }


@dataclass(frozen=True)
class FlowRun:
  seed: Seed
  dumps: list[dict[str, Any]]
  register: dict[str, Any]
  posted: list[Posted]
  # The verifikat each flow wrote: (id, source type).
  entries: list[list[tuple[str, str]]]

  @property
  def recorded(self) -> dict[str, Any]:
    return {"dumps": self.dumps, "register": self.register}


async def seed_all(session: AsyncSession) -> Seed:
  s = await seed_company(session)
  owner = {"user_id": s.user_id, "company_id": s.company_id}
  await insert_row(session, "company_settings", {**owner, "entity_type": "aktiebolag", "accounting_method": "accrual", "vat_registered": True})
  domestic, eu = uuid4(), uuid4()
  for supplier_id, name, supplier_type, currency in (
    (domestic, "Kontorsbolaget AB", "swedish_business", "SEK"),
    (eu, "Hosting GmbH", "eu_business", "EUR"),
  ):
    await insert_row(session, "suppliers", {"id": supplier_id, **owner, "name": name, "supplier_type": supplier_type, "default_currency": currency})
  return Seed(session, s.user_id, s.company_id, s.fiscal_period_id, str(domestic), str(eu))


async def source_types(seed: Seed) -> dict[str, str]:
  """Every verifikat of the company, live or not, with its source type."""
  found = await rows(seed.session, "SELECT id::text AS id, source_type FROM journal_entries WHERE company_id = :c", c=seed.company_id)
  return {row["id"]: row["source_type"] for row in found}


async def run_flows(session: AsyncSession) -> FlowRun:
  seed = await seed_all(session)
  dumps: list[dict[str, Any]] = []
  posted: list[Posted] = []
  entries: list[list[tuple[str, str]]] = []
  for flow in FLOWS:
    before = await source_types(seed)
    posted.append(await run_with_actor(USER, lambda flow=flow: flow.run(seed)))
    written = [(entry_id, source) for entry_id, source in (await source_types(seed)).items() if entry_id not in before]
    assert written, f"{flow.name}: the flow wrote a verifikat"
    entries.append(written)
    dumps.append({"flow": flow.name, "entries": await dump_entries(session, seed.company_id, [entry_id for entry_id, _ in written])})
  return FlowRun(seed, dumps, await register_of(seed), posted, entries)


async def commit_pending_operation(
  session: AsyncSession, user_id: UUID, company_id: UUID, operation: Mapping[str, Any], *, commit_method: str, actor: Mapping[str, Any]
) -> dict[str, Any]:
  """commit.ts commitPendingOperation in brief: commitCreateSupplierInvoiceFromInbox and commitCreditSupplierInvoice, the
  staged params handed to their door inside the operation's scope. A staged line keeps its quantity and unit price."""
  params = operation["params"]

  async def execute() -> dict[str, Any]:
    if operation["operation_type"] == "credit_supplier_invoice":
      ctx = OperationContext(session, company_id, user_id, log)
      data = done(await credit_supplier_invoice(ctx, params["supplier_invoice_id"], {"inbox_item_id": params["inbox_item_id"]}))
      return {"credit_note_id": data["credit_note"]["id"], "journal_entry_id": data["journal_entry_id"]}
    assert operation["operation_type"] == "create_supplier_invoice_from_inbox"
    items = [{key: line[key] for key in ("description", "quantity", "unit_price", "account_number", "vat_rate")} for line in params["items"]]
    header = ("supplier_id", "supplier_invoice_number", "invoice_date", "due_date", "currency", "vat_treatment")
    body = CreateSupplierInvoiceSchema.model_validate({**{key: params[key] for key in header}, "items": items})
    ctx = inbox_convert.OperationContext(session, company_id, user_id, log)
    data = done(await inbox_convert.convert_inbox_item_to_supplier_invoice(ctx, params["inbox_item_id"], body))
    return {"supplier_invoice_id": data["invoice"]["id"], "inbox_item_id": params["inbox_item_id"]}

  return {"status": "committed", "data": await commit_scope.run_in_operation_commit(str(operation["id"]), execute)}


@pytest_asyncio.fixture
async def db(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncSession:
  """The test's session with the refusing triggers (`refusing` switches them on) and agent's stand-ins in place."""
  await session.execute(
    text("""
      CREATE FUNCTION pg_test_si_refuse_link() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        IF NEW.supplier_invoice_number = current_setting('pgtest.refuse_invoice_link', true)
           AND OLD.registration_journal_entry_id IS NULL AND NEW.registration_journal_entry_id IS NOT NULL THEN
          RAISE EXCEPTION 'pg-test: invoice link refused';
        END IF;
        RETURN NEW;
      END; $$
    """)
  )
  await session.execute(
    text("""
      CREATE FUNCTION pg_test_si_refuse_insert() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        IF coalesce(current_setting('pgtest.refuse_' || TG_TABLE_NAME, true), '') <> '' THEN
          RAISE EXCEPTION 'pg-test: % refused', TG_TABLE_NAME;
        END IF;
        RETURN NEW;
      END; $$
    """)
  )
  await session.execute(text("CREATE TRIGGER pg_test_si_refuse BEFORE UPDATE ON supplier_invoices FOR EACH ROW EXECUTE FUNCTION pg_test_si_refuse_link()"))
  for table in EVENT_TABLES:
    await session.execute(text(f"CREATE TRIGGER pg_test_si_refuse BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION pg_test_si_refuse_insert()"))

  # The purchasing suite's shared fakes switch the on-demand BAS accounts off (as engine.test.ts does); these companies
  # start without a chart and need them.
  monkeypatch.setattr(account_backfill, "backfill_standard_bas_accounts", backfill_standard_bas_accounts)
  if payroll_parity._is_stub(commit_scope.run_in_operation_commit):
    monkeypatch.setattr(commit_scope, "run_in_operation_commit", payroll_parity.run_in_operation_commit)
    monkeypatch.setattr(commit_scope, "committing_operation_id", payroll_parity._committing.get)
  fake_if_stubbed(monkeypatch, agent, "commit_pending_operation", commit_pending_operation)
  return session


@pytest.fixture
def posting_events(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
  """vi.stubEnv('POSTING_EVENTS', mode)."""
  return lambda mode: monkeypatch.setattr(settings, "POSTING_EVENTS", mode)


def refused(result: CreateSupplierInvoiceResult | OperationOutcome | inbox_convert.ConvertOutcome) -> str | None:
  assert not result.ok, result
  return result.code


class TestPostingParitySupplierInvoices:
  async def test_books_the_flows_exactly_as_before_the_move_with_posting_events_off(self, db: AsyncSession, posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    assert (await run_flows(db)).recorded == fixture()

  async def test_off_writes_no_business_event(self, db: AsyncSession, posting_events: Callable[[str], None]) -> None:
    posting_events("off")
    company_id = (await run_flows(db)).seed.company_id
    assert await event_links(db, company_id) == []
    assert not any((await link_counts(db, company_id)).values())

  async def test_books_the_same_verifikat_with_shadow_and_links_exactly_one_event_to_every_verifikat_a_door_wrote(
    self, db: AsyncSession, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    off = await run_flows(db)
    posting_events("shadow")
    shadow = await run_flows(db)
    assert shadow.recorded == off.recorded
    assert shadow.recorded == fixture()

    seed = shadow.seed
    # Every verifikat the moved producers wrote has exactly one link.
    assert await link_counts(db, seed.company_id) == {entry_id: 1 for written in shadow.entries for entry_id, _ in written}

    links = await event_links(db, seed.company_id)
    assert len({link["id"] for link in links}) == sum(len(flow.events) for flow in FLOWS)
    keys = {
      row["id"]: row["idempotency_key"]
      for row in await rows(db, "SELECT id::text AS id, idempotency_key FROM business_events WHERE company_id = :c", c=seed.company_id)
    }
    today = await scalar(db, "SELECT (now() AT TIME ZONE 'Europe/Stockholm')::date::text")
    operations: set[str] = set()
    for flow, posted, written in zip(FLOWS, shadow.posted, shadow.entries, strict=True):
      # Every verifikat the flow wrote belongs to one of its events.
      assert sorted(source for _, source in written) == sorted(expected.entry for expected in flow.events), flow.name
      for expected in (recorded_event(flow, expected) for expected in flow.events):
        label = f"{flow.name}: {expected.kind}"
        [wanted] = [entry_id for entry_id, source in written if source == expected.entry]
        [owner] = {link["id"] for link in links if link["journal_entry_id"] == wanted}
        own = [link for link in links if link["id"] == owner]
        assert {link["journal_entry_id"] for link in own if link["entry_status"] in LIVE} == {wanted}, label
        assert {link["role"] for link in own} == {expected.role}, label
        event = own[0]
        subject_id = posted.invoice_ids[expected.subject]
        party_id = None if expected.party is None else {"domestic": seed.domestic, "eu": seed.eu}[expected.party]
        fields = {
          "kind": expected.kind,
          "category": None,
          "occurred_on": today if expected.occurred_on == "today" else expected.occurred_on,
          "subject_type": "supplier_invoice",
          "subject_id": subject_id,
          "party_type": "supplier" if party_id else None,
          "party_id": party_id,
          "currency": expected.currency,
          "amount": expected.amount,
          "amount_sek": expected.amount_sek,
          "tax_amounts": [] if expected.vat is None else [{"tax": "vat", "treatment": "standard_25", "amount_sek": expected.vat}],
          "jurisdiction": "SE",
          "actor_type": "user",
        }
        assert {key: event[key] for key in fields} == fields, label
        evidence = event["evidence"]
        assert evidence.get("link_basis") == expected.link_basis, label
        assert evidence.get("document_id") == (None if expected.document is None else posted.document_ids[expected.document]), label
        assert evidence.get("inbox_item_id") == (None if expected.inbox is None else posted.inbox_item_ids[expected.inbox]), label
        # References only: no supplier name in the evidence.
        assert not re.search("Kontorsbolaget|Hosting GmbH", json.dumps(evidence)), label
        if expected.mapping_source:
          assert (event["mapping_version"] or "").startswith(f"{expected.mapping_source}@"), f"{label}: {event['mapping_version']}"
        else:
          assert event["mapping_version"] is None, label
        key = f"purchase.registered:supplier_invoice:{subject_id}" if expected.kind == "purchase.registered" else None
        assert keys[owner] == key, label
        operation_id = event["pending_operation_id"]
        if expected.link_basis == STAGED:
          assert re.fullmatch(r"[0-9a-f-]{36}", operation_id or ""), label
          assert evidence["link_evidence"] == {"pending_operation_id": operation_id}, label
          operations.add(operation_id)
        else:
          assert operation_id is None, label
    # The staged create, the staged inbox conversion and the staged credit.
    assert len(operations) == (2 if UNSTAMPED_BY_CONVERT else 3)

  async def test_shadow_posts_through_a_failed_event_or_link_write_and_strict_stops_before_a_voucher_number_is_drawn(
    self, db: AsyncSession, posting_events: Callable[[str], None]
  ) -> None:
    await run_with_actor(USER, lambda: self._failed_event_and_link_writes(db, posting_events))

  async def _failed_event_and_link_writes(self, db: AsyncSession, posting_events: Callable[[str], None]) -> None:
    seed = await seed_all(db)
    numbers = (f"FAIL-{n}" for n in range(1, 100))

    async def drawn_numbers() -> int:
      return await last_voucher_number(db, seed.company_id)

    async def inbox_item(file_name: str) -> str:
      return await insert_inbox_item(seed, await insert_document(seed, file_name), {"documentKind": "supplier_invoice"})

    for table in EVENT_TABLES:
      # Shadow: every door posts, without the event (or its link).
      posting_events("shadow")
      before = await drawn_numbers()
      to_uncredit = await create(seed, domestic_invoice(seed, next(numbers), "2026-08-03"))
      deferred_number, registered_number, converted_number = next(numbers), next(numbers), next(numbers)
      deferred = await create_deferred(seed, domestic_invoice(seed, deferred_number, "2026-08-04"))
      item_id = await inbox_item(f"{table}-inkorg.pdf")
      async with refusing(db, table):
        await create(seed, domestic_invoice(seed, registered_number, "2026-08-05"))
        done(await book_supplier_invoice(seed.ctx, deferred))
        done(await convert(seed, item_id, domestic_invoice(seed, converted_number, "2026-08-06")))
        credit_note_id = await credit(seed, to_uncredit, {"credit_date": "2026-08-07"})
        undone = done(await uncredit_supplier_invoice(seed.ctx, to_uncredit))
      written = [
        await registration_of(seed, registered_number),
        await registration_of(seed, deferred_number),
        await registration_of(seed, converted_number),
        await scalar(db, "SELECT registration_journal_entry_id::text FROM supplier_invoices WHERE id = CAST(:id AS uuid)", id=credit_note_id),
        str(undone["reversal_entry_id"]),
      ]
      counts = await link_counts(db, seed.company_id)
      assert [counts.get(entry_id or "") for entry_id in written] == [0] * 5, table
      # The first registration (before the refusal), then the five above.
      assert await drawn_numbers() == before + 6, table

      # Strict: each door stops before a voucher number is drawn.
      strict_deferred_number = next(numbers)
      strict_deferred = await create_deferred(seed, domestic_invoice(seed, strict_deferred_number, "2026-08-10"))
      to_credit = await create(seed, domestic_invoice(seed, next(numbers), "2026-08-11"))
      to_uncredit = await create(seed, domestic_invoice(seed, next(numbers), "2026-08-12"))
      await credit(seed, to_uncredit, {"credit_date": "2026-08-13"})
      strict_item = await inbox_item(f"{table}-strict.pdf")
      async with refusing(db, table):
        posting_events("strict")
        drawn = await drawn_numbers()

        refused_number = next(numbers)
        assert refused(await try_create(seed, domestic_invoice(seed, refused_number, "2026-08-14"))) == "SI_CREATE_FAILED", table
        # Nothing reached the books, so the invoice row is removed.
        assert await invoice_row(seed, refused_number) is None, table

        assert refused(await book_supplier_invoice(seed.ctx, strict_deferred)) == "SI_BOOK_FAILED", table
        assert await invoice_row(seed, strict_deferred_number) is not None, table
        assert await registration_of(seed, strict_deferred_number) is None, table

        assert refused(await convert(seed, strict_item, domestic_invoice(seed, next(numbers), "2026-08-15"))) == "SI_CREATE_FAILED", table
        assert refused(await credit_supplier_invoice(seed.ctx, to_credit, {"credit_date": "2026-08-16"})) == "SI_CREDIT_FAILED", table
        assert refused(await uncredit_supplier_invoice(seed.ctx, to_uncredit)) == "SI_UNCREDIT_FAILED", table
        assert await drawn_numbers() == drawn, table

    # With nothing refused, strict registers and credits with their events, the next numbers in the series: none of the
    # refusals above left a gap.
    posting_events("strict")
    before = await drawn_numbers()
    invoice_id = await create(seed, domestic_invoice(seed, next(numbers), "2026-08-20"))
    await credit(seed, invoice_id, {"credit_date": "2026-08-21"})
    assert await drawn_numbers() == before + 2
    entries = await rows(
      db,
      """
      SELECT registration_journal_entry_id::text AS id FROM supplier_invoices
       WHERE id = CAST(:id AS uuid) OR credited_invoice_id = CAST(:id AS uuid)
      """,
      id=invoice_id,
    )
    counts = await link_counts(db, seed.company_id)
    assert [counts.get(row["id"]) for row in entries] == [1, 1]
    for series in ("A", "D"):
      assert await detect_voucher_gaps(db, seed.company_id, seed.fiscal_period_id, series) == [], series
