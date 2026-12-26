"""Ports of src/lib/collections/__tests__/settlements.test.ts and of posting-events.test.ts's payout cases, against the migrated
database: the engine, the document link and the bank link are the real ones, where the TS mocked them. The provider, the archive, the
copies and the booking of collected payments are the TS's injected doubles."""

import itertools
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import posting_port
from api.bookkeeping.service import AccountsNotInChartError
from api.invoices import collections_settlements
from api.invoices.collections_adapters.fake import fake_pdf_document
from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_rows import Row, read_row, read_rows
from api.invoices.collections_service_deps import load_connection_by_id
from api.invoices.collections_settlement_posting import SettlementHeld, SettlementPlan, SettlementVoucher
from api.invoices.collections_settlements import (
  SETTLEMENT_VAT_INVOICE_ACCEPTED,
  SettlementServiceDeps,
  book_settlement,
  collection_settlement_business_event,
  find_hand_booked_payout,
  import_settlements,
  link_payout_bank_row,
  preview_settlement_voucher,
  resolve_possible_duplicate,
  run_settlement_sync,
  store_settlement,
)
from api.models.user import User
from api.money import sum_ore
from api.tests.fixtures.bank_row_shapes import Books, link
from api.tests.fixtures.pg import Line, commit_checks, insert_cash_account, insert_posted_journal_entry, insert_transaction
from api.tests.invoicing import test_collected_payments as collected_payments
from api.tests.invoicing.conftest import insert_invoice, refuse, upsert_settings
from api.tests.invoicing.test_collected_payments import NOW, assert_matches
from api.tests.invoicing.test_collections_settlement_posting import MULTI_CLAIM, SAMPLES
from api.tests.tenancy.conftest import make_company
from api.transactions.link_journal_entry import link_transaction_to_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

NOW_ISO = NOW.isoformat()
UNKNOWN = "11111111-1111-4111-8111-111111111111"
FOREIGN_INVOICE = "6f1c2a40-3b7e-4d1a-9c55-0a1b2c3d4e99"
NOTHING = {"imported": 0, "booked": 0, "needsMapping": 0, "acknowledged": 0, "bankLinked": 0, "failed": 0, "deferred": 0}
UNREACHABLE = {"code": "CONNECTOR_UPSTREAM_ERROR", "retryable": True}
_numbers = itertools.count(9000)


class Provider:
  """The adapter's settlement calls: what it was asked, and what it answers or raises next."""

  route = "fake"

  def __init__(self) -> None:
    self.calls: list[tuple[str, Any, Any]] = []
    self.offered: list[dict[str, Any]] = []
    self.errors: dict[str, list[Exception]] = {}
    self.on_mark: Any = lambda: None

  def sent(self, operation: str) -> list[Any]:
    return [request for name, _, request in self.calls if name == operation]

  def _asked(self, operation: str, ctx: Any, request: Any) -> None:
    self.calls.append((operation, ctx, request))
    if self.errors.get(operation):
      raise self.errors[operation].pop(0)

  async def settlements(self, ctx: Any, request: Any) -> list[dict[str, Any]]:
    self._asked("settlements", ctx, request)
    return [{key: s[key] for key in ("settlementRef", "paymentDate", "amount", "currency", "statusOk")} for s in self.offered]

  async def settlement(self, ctx: Any, request: Any) -> dict[str, Any]:
    self._asked("settlement", ctx, request)
    return self.offered[0]

  async def settlement_document(self, ctx: Any, request: Any) -> dict[str, Any]:
    self._asked("settlement_document", ctx, request)
    return fake_pdf_document("Avrakning-7731.pdf")

  async def mark_settlement_booked(self, ctx: Any, request: Any) -> None:
    self._asked("mark_settlement_booked", ctx, request)
    self.on_mark()


def settlement_line(kind: str, amount: Any, **overrides: Any) -> dict[str, Any]:
  return {
    "kind": kind,
    "amount": Decimal(str(amount)),
    "inPayout": kind != "informational",
    "taxAmount": Decimal(0),
    "recipient": "creditor",
    "caseRef": None,
    "invoiceRef": None,
    "originalInvoiceRefs": [],
    "providerType": "Capital/Creditor/CreditorMainClaim",
    "description": None,
    **overrides,
  }


def amounts(*rows: tuple[str, Any, Any]) -> list[tuple[str, Decimal, Decimal]]:
  return [(account, Decimal(str(debit)), Decimal(str(credit))) for account, debit, credit in rows]


def voucher_lines(plan: SettlementPlan | None) -> list[tuple[str, Decimal, Decimal]]:
  assert isinstance(plan, SettlementVoucher)
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in plan.lines]


@dataclass
class World(collected_payments.World):
  provider: Provider = field(default_factory=Provider)
  payment: str = ""
  collected_bookings: list[tuple[str, str, Any]] = field(default_factory=list)
  copies: list[dict[str, Any]] = field(default_factory=list)
  copy_errors: list[Exception] = field(default_factory=list)
  bank_links: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
  bank_link_answers: list[dict[str, Any]] = field(default_factory=list)

  # ── the injected doubles ──

  async def book_collected(self, _session: AsyncSession, company_id: Any, payment_id: str, *, user_id: Any, **_: Any) -> dict[str, Any]:
    self.collected_bookings.append((str(company_id), payment_id, user_id))
    return {"ok": True}

  async def archive_settlement(self, _session: AsyncSession, *, company_id: Any, user_id: Any, document: Mapping[str, Any]) -> str:
    self.archived.append({"company_id": company_id, "user_id": user_id, "document": document})
    return await self.document(document["filename"])

  async def copy(self, _session: AsyncSession, **params: Any) -> str:
    self.copies.append(params)
    if self.copy_errors:
      raise self.copy_errors.pop(0)
    return f"copy-{params['journal_entry_id']}"

  async def link_row(self, session: AsyncSession, user_id: Any, company_id: Any, params: dict[str, Any]) -> Mapping[str, Any]:
    self.bank_links.append((str(user_id), params))
    if self.bank_link_answers:
      return self.bank_link_answers.pop(0)
    return await link_transaction_to_journal_entry(session, user_id, company_id, params)

  def deps(self, **overrides: Any) -> SettlementServiceDeps:
    base = SettlementServiceDeps(
      now=NOW,
      adapter_for=lambda _route: cast(Any, self.provider),
      vat_invoice_accepted=True,
      archive_document=self.archive_settlement,
      copy_document=self.copy,
      link_bank_row=self.link_row,
      book_collected=self.book_collected,
    )
    return replace(base, **overrides)

  # ── the payout ──

  def provider_settlement(self, **overrides: Any) -> dict[str, Any]:
    own = {"caseRef": "claim-1", "invoiceRef": self.invoice, "description": "Kapital, Tolvan Tolvansson"}
    return {
      "settlementRef": "7731",
      "paymentDate": "2026-10-01",
      "amount": Decimal("843.75"),
      "currency": "SEK",
      "statusOk": True,
      "settlementDate": "2026-10-01",
      "statusCode": "OK/Valid",
      "bankReference": "PAYOUT 7731",
      "lines": [
        settlement_line("principal", 1000, **own),
        settlement_line("agency_commission", 125, taxAmount=Decimal("31.25"), recipient="agency", providerType="Capital/Agency/CollectionProvision"),
        settlement_line("agency_fee_vat", 31.25, recipient="agency", providerType="Capital/Agency/Tax"),
        settlement_line("informational", 60, recipient="agency", providerType="CaseFee/Agency/None"),
      ],
      "raw": {"settlementId": 7731},
      **overrides,
    }

  async def provider_connection(self) -> Row:
    row = await load_connection_by_id(self.session, self.company, self.connection)
    assert row is not None
    return row

  async def store(self, settlement: Mapping[str, Any] | None = None) -> str | None:
    return await store_settlement(self.session, await self.provider_connection(), settlement or self.provider_settlement())

  async def stored(self, settlement: Mapping[str, Any] | None = None) -> str:
    settlement_id = await self.store(settlement)
    assert settlement_id is not None
    return settlement_id

  async def imported(self) -> dict[str, int]:
    return await import_settlements(self.session, await self.provider_connection(), self.deps())

  async def book_payout(self, settlement_id: str, user_id: UUID | None = None, *, company: UUID | None = None, **overrides: Any) -> dict[str, Any]:
    result = await book_settlement(self.session, company or self.company, settlement_id, user_id=user_id, deps=self.deps(**overrides))
    await commit_checks(self.session)
    return result

  async def preview(self, settlement_id: str, choices: Sequence[Mapping[str, Any]] = (), *, accepted: bool | None = True) -> SettlementPlan | None:
    return await preview_settlement_voucher(self.session, self.company, settlement_id, choices, vat_invoice_accepted=accepted)

  async def resolve(self, settlement_id: str, resolution: str, reason: str | None = None) -> dict[str, Any]:
    return await resolve_possible_duplicate(
      self.session, self.company, settlement_id, user_id=self.user, resolution=resolution, reason=reason, deps=self.deps()
    )

  # ── what is stored ──

  async def settlements(self) -> list[Row]:
    return await read_rows(self.session, "SELECT * FROM collection_settlements WHERE company_id = :c ORDER BY created_at", c=self.company)

  async def settlement(self, settlement_id: str) -> Row:
    row = await read_row(self.session, "SELECT * FROM collection_settlements WHERE id = CAST(:i AS uuid)", i=settlement_id)
    assert row is not None
    return row

  async def lines(self) -> list[Row]:
    return await read_rows(self.session, "SELECT * FROM collection_settlement_lines WHERE company_id = :c ORDER BY settlement_id, position", c=self.company)

  async def place_vat(self, account: str) -> None:
    await self.session.execute(
      text("UPDATE collection_settlement_lines SET account_number = :a, account_chosen_by = :u WHERE company_id = :c AND kind = 'agency_fee_vat'"),
      {"a": account, "u": self.user, "c": self.company},
    )

  async def payout_vouchers(self) -> list[Row]:
    return await read_rows(
      self.session, "SELECT * FROM journal_entries WHERE company_id = :c AND source_type = 'collection_settlement' AND status <> 'cancelled'", c=self.company
    )

  async def entry_lines(self, entry_id: str) -> list[tuple[str, Decimal, Decimal]]:
    rows = await read_rows(self.session, "SELECT * FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid) ORDER BY sort_order", e=entry_id)
    return [(row["account_number"], row["debit_amount"], row["credit_amount"]) for row in rows]

  async def bank_row(self, *, day: date = date(2026, 10, 2), amount: Any = "843.75", description: str = "Insättning PAYOUT 7731", **values: Any) -> str:
    return str(
      await insert_transaction(self.session, self.company, self.user, amount=Decimal(str(amount)), transaction_date=day, description=description, **values)
    )

  async def transaction(self, transaction_id: str) -> Row:
    row = await read_row(self.session, "SELECT * FROM transactions WHERE id = CAST(:i AS uuid)", i=transaction_id)
    assert row is not None
    return row

  async def payout_entry(self, **values: Any) -> UUID:
    """A posted voucher of the payout, booked by hand unless `values` say otherwise."""
    lines = [Line("1930", debit_amount="843.75"), Line("1689", credit_amount="843.75")]
    header: dict[str, Any] = {"entry_date": date(2026, 10, 1), "voucher_series": "M", "voucher_number": next(_numbers), **values}
    return await insert_posted_journal_entry(self.session, self.seeded, lines=lines, **header)

  async def earlier_voucher(self, settlement_id: str) -> str:
    """The payout voucher of a run that died after booking it."""
    return str(await self.payout_entry(source_type="collection_settlement", source_id=UUID(settlement_id)))

  async def add_case(self, invoice: str, ref: str) -> str:
    row = await read_row(
      self.session,
      """
      INSERT INTO collection_cases (company_id, invoice_id, connection_id, origin, start_step, submission_status, provider_case_ref, stage, claim_amount,
                                    bank_check)
      VALUES (:c, CAST(:i AS uuid), CAST(:n AS uuid), 'handover', 'reminder', 'registered', :ref, 'reminder', 1000, '{"outcome": "pass"}') RETURNING id
      """,
      c=self.company,
      i=invoice,
      n=self.connection,
      ref=ref,
    )
    assert row is not None
    return row["id"]

  async def add_invoice(self, number: str, amount: int) -> str:
    money = {"subtotal": amount, "vat_amount": 0, "total": amount, "remaining_amount": amount}
    return str(await insert_invoice(self.session, self.company, self.user, status="sent", invoice_number=number, **money))

  async def booked_capital(self, case: str, invoice: str, capital: int, ref: str) -> str:
    """A collected payment whose C voucher is posted."""
    entry = await self.voucher()
    payment = await self.collected(
      case_id=case, invoice_id=invoice, provider_payment_ref=ref, total=capital, to_agency=0, capital_paid=capital, paid_at="2026-09-27"
    )
    return await self._as_booked(payment, invoice, entry, ref, capital)

  async def _as_booked(self, payment: str, invoice: str, entry: str, ref: str, capital: int) -> str:
    row = await read_row(
      self.session,
      """
      INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, source, external_ref, journal_entry_id)
      VALUES (:u, :c, CAST(:i AS uuid), '2026-09-27', :amount, 'SEK', 'collections', :ref, CAST(:e AS uuid)) RETURNING id
      """,
      u=self.user,
      c=self.company,
      i=invoice,
      amount=capital,
      ref=ref,
      e=entry,
    )
    assert row is not None
    await self.set("collection_collected_payments", payment, status="booked", journal_entry_id=UUID(entry), invoice_payment_id=UUID(row["id"]), booked_at=NOW)
    return payment


@pytest_asyncio.fixture
async def world(session: AsyncSession, user: User) -> World:
  base = await collected_payments.world.__wrapped__(session, user)  # type: ignore[attr-defined]
  world = World(session, base.user, base.opener, base.company, base.seeded, base.connection, base.invoice, base.case)
  await world.set("collection_connections", world.connection, connection_handle="handle-1", clearing_account="1689", payout_account="1930")
  await world.set("collection_cases", world.case, provider_case_ref="claim-1")
  await upsert_settings(session, world.company, user.id, vat_registered=True)
  for account, kind, normal in (("1930", "asset", "debit"), ("1689", "asset", "debit"), ("6062", "expense", "debit"), ("2641", "liability", "credit")):
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance)
        VALUES (:u, :c, :a, :a, :class, :group, :kind, :normal) ON CONFLICT DO NOTHING
      """),
      {"u": user.id, "c": world.company, "a": account, "class": int(account[0]), "group": account[:2], "kind": kind, "normal": normal},
    )
  world.payment = await world.booked_capital(world.case, world.invoice, 1000, "pay-1")
  return world


@pytest.fixture
def _sessions(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  """The run's own sessions are savepoints on the test's connection, committed as the worker commits them."""
  maker = async_sessionmaker(bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")

  class Session:
    async def __aenter__(self) -> AsyncSession:
      self.session = maker()
      return self.session

    async def __aexit__(self, failed: Any, *_: Any) -> None:
      await (self.session.rollback() if failed else self.session.commit())
      await self.session.close()

  monkeypatch.setattr(collections_settlements, "AsyncSessionMaker", Session)


async def sync(world: World, *, import_all: bool = False, budget_ms: float = float("inf"), clock: Any = lambda: 0, **overrides: Any) -> dict[str, int]:
  return await run_settlement_sync(import_all=import_all, budget_ms=budget_ms, clock=clock, deps=world.deps(**overrides))


class TestCollectionSettlementBusinessEvent:
  def test_records_the_payout_as_sale_payout_settled_with_its_document_and_rule_source(self) -> None:
    document = "00000000-0000-4000-8000-000000000d01"
    event = collection_settlement_business_event({"payment_date": "2026-10-14", "amount": Decimal("1234.5")}, document)
    assert re.match(r"se\.collections-settlement-lines@", event.pop("mappingVersion"))
    # No subject and no party.
    assert event == {
      "kind": "sale.payout_settled",
      "category": None,
      "occurredOn": "2026-10-14",
      "currency": "SEK",
      "amount": Decimal("1234.5"),
      "amountSek": Decimal("1234.5"),
      "taxAmounts": [],
      "evidence": {"direction": "in", "document_id": document},
      "jurisdiction": "SE",
    }

  def test_names_no_document_while_the_payout_has_none(self) -> None:
    assert collection_settlement_business_event({"payment_date": "2026-10-14", "amount": Decimal(10)}, None)["evidence"] == {"direction": "in"}


@pytest.mark.asyncio
class TestStoreSettlement:
  async def test_stores_the_payout_once_each_line_tied_to_its_case_and_invoice_without_the_provider_free_text(self, world: World) -> None:
    settlement = await world.stored()
    assert await world.store() is None
    [row] = await world.settlements()
    assert_matches(
      row,
      {
        "id": settlement,
        "connection_id": world.connection,
        "provider_settlement_ref": "7731",
        "payment_date": "2026-10-01",
        "amount": Decimal("843.75"),
        "status": "received",
        "bank_reference": "PAYOUT 7731",
        "raw": {"settlementId": 7731},
      },
    )
    lines = await world.lines()
    assert [[line[k] for k in ("position", "kind", "case_id", "invoice_id", "amount", "tax_amount")] for line in lines] == [
      [0, "principal", world.case, world.invoice, 1000, 0],
      [1, "agency_commission", None, None, 125, Decimal("31.25")],
      [2, "agency_fee_vat", None, None, Decimal("31.25"), 0],
      [3, "informational", None, None, 60, 0],
    ]
    assert all(line["description"] is None for line in lines)
    assert "Tolvan" not in str(lines)

  async def test_keeps_only_the_companys_own_invoices_on_a_merged_line_and_stores_an_invalid_payout_as_failed(self, world: World) -> None:
    merged = [await world.add_invoice(number, 400) for number in ("2001", "2002")]
    line = settlement_line("principal", 800, caseRef="parent-claim", invoiceRef=FOREIGN_INVOICE, originalInvoiceRefs=[*merged, FOREIGN_INVOICE, "not-a-uuid"])
    await world.stored(world.provider_settlement(settlementRef="7732", statusOk=False, lines=[line]))
    assert [row["status"] for row in await world.settlements()] == ["failed"]
    [stored] = await world.lines()
    assert_matches(stored, {"case_id": None, "invoice_id": None, "original_invoice_ids": merged})


@pytest.mark.asyncio
class TestImportSettlements:
  async def test_reads_since_the_first_lookback_then_since_the_last_payout_less_the_overlap(self, world: World) -> None:
    world.provider.offered = [world.provider_settlement()]
    assert await world.imported() == {"listed": 1, "stored": 1}
    [(_, ctx, request)] = [call for call in world.provider.calls if call[0] == "settlements"]
    assert (ctx.company_id, ctx.connection_handle, request) == (str(world.company), "handle-1", {"since": "2026-06-08"})

    assert await world.imported() == {"listed": 1, "stored": 0}
    assert world.provider.sent("settlements")[1] == {"since": "2026-09-17"}
    assert len(world.provider.sent("settlement")) == 1

  async def test_leaves_no_payout_whose_lines_could_not_be_stored_so_the_next_import_stores_it_whole(self, world: World) -> None:
    world.provider.offered = [world.provider_settlement()]
    async with refuse(world.session, "collection_settlement_lines", "INSERT"):
      with pytest.raises(Exception, match="connection reset"):
        await world.imported()
    assert await world.settlements() == []
    assert await world.imported() == {"listed": 1, "stored": 1}
    assert len(await world.lines()) == 4

  async def test_stores_nothing_when_the_provider_answers_another_payout_than_the_one_asked_for(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.provider.offered = [world.provider_settlement()]

    async def other(*_: Any) -> dict[str, Any]:
      return world.provider_settlement(settlementRef="9999")

    monkeypatch.setattr(world.provider, "settlement", other)
    assert await world.imported() == {"listed": 1, "stored": 0}
    assert await world.settlements() == []


@pytest.mark.asyncio
class TestBookSettlement:
  async def test_books_the_voucher_with_the_pdf_as_underlag_ties_the_collected_payment_and_tells_the_provider(self, world: World) -> None:
    settlement = await world.stored()
    result = await world.book_payout(settlement, world.user)
    [entry] = await world.payout_vouchers()
    assert result == {"ok": True, "journalEntryId": entry["id"], "alreadyBooked": False, "acknowledged": True}
    assert_matches(
      entry,
      {
        "status": "posted",
        "user_id": str(world.user),
        "fiscal_period_id": str(world.seeded.fiscal_period_id),
        "entry_date": "2026-10-01",
        "source_id": settlement,
        "description": "Utbetalning från Acme Inkasso PAYOUT 7731",
      },
    )
    assert await world.entry_lines(entry["id"]) == amounts(("1930", 843.75, 0), ("1689", 0, 1000), ("6062", 125, 0), ("2641", 31.25, 0))

    [archived] = world.archived
    assert_matches(archived, {"company_id": str(world.company), "user_id": str(world.user)})
    row = await world.settlement(settlement)
    assert_matches(
      row,
      {
        "status": "booked",
        "journal_entry_id": entry["id"],
        "booked_by": str(world.user),
        "booking_lease_until": None,
        "provider_acknowledged_at": NOW_ISO,
      },
    )
    document = await read_row(
      world.session, "SELECT journal_entry_id, link_basis FROM document_attachments WHERE id = CAST(:d AS uuid)", d=row["document_attachment_id"]
    )
    assert document == {"journal_entry_id": entry["id"], "link_basis": "system_derived"}
    assert [(line["account_number"], line["vat_account_number"], line["booked"]) for line in await world.lines()] == [
      ("1689", None, True),
      ("6062", None, True),
      ("2641", None, True),
      (None, None, False),
    ]
    payment = await world.row(world.payment)
    assert payment["settlement_id"] == settlement
    # The settlement PDF is underlag of the C voucher it settles too, as a copy.
    assert world.copies == [
      {
        "company_id": str(world.company),
        "user_id": str(world.user),
        "document_id": row["document_attachment_id"],
        "journal_entry_id": payment["journal_entry_id"],
        "scope": f"collection-settlement:{settlement}",
      }
    ]
    _, ctx, marked = world.provider.calls[-1]
    assert (ctx.company_id, ctx.connection_handle) == (str(world.company), "handle-1")
    assert marked == {"idempotencyKey": f"{settlement}:{entry['id']}", "settlementRef": "7731", "internalRef": entry["id"]}

  async def test_stays_unbooked_when_a_copy_of_the_pdf_fails_and_books_once_on_the_next_attempt(self, world: World) -> None:
    """Accounted kept the voucher its own request had committed and finished it; here the booking is one transaction."""
    settlement = await world.stored()
    world.copy_errors = [RuntimeError("storage down")]
    with pytest.raises(RuntimeError, match="storage down"):
      await world.book_payout(settlement, world.user)
    assert_matches(await world.settlement(settlement), {"status": "received", "booking_lease_until": None, "document_attachment_id": None})
    assert await world.payout_vouchers() == []
    assert world.provider.sent("mark_settlement_booked") == []

    result = await world.book_payout(settlement, world.user)
    [entry] = await world.payout_vouchers()
    assert_matches(result, {"ok": True, "journalEntryId": entry["id"]})
    assert len(world.copies) == 2
    assert world.copies[1]["journal_entry_id"] == (await world.row(world.payment))["journal_entry_id"]

  async def test_never_clears_the_capital_of_a_collected_payment_whose_voucher_a_rebook_reversed_but_did_not_finish(self, world: World) -> None:
    # The rebook died between its storno and its release: the payment still reads booked.
    entry, storno = (await world.row(world.payment))["journal_entry_id"], await world.voucher()
    await world.set("journal_entries", entry, status="reversed", reversed_by_id=UUID(storno))
    settlement = await world.stored()
    assert_matches(await world.book_payout(settlement, world.user), {"ok": False, "outcome": "needs_mapping", "reason": "collected_payment_unbooked"})
    assert await world.payout_vouchers() == []
    assert_matches(await world.row(world.payment), {"status": "booked", "settlement_id": None})

    # Once the rebook is finished (the payment booked again on a posted voucher) the payout books.
    await world.set("collection_collected_payments", world.payment, journal_entry_id=UUID(await world.voucher()))
    assert (await world.book_payout(settlement, world.user))["ok"]

  async def test_books_the_cases_pending_collected_payments_first(self, world: World) -> None:
    pending = await world.collected(provider_payment_ref="pay-2", paid_at="2026-09-28", capital_paid=50, total=50, to_agency=0)
    await world.book_payout(await world.stored())
    assert world.collected_bookings == [(str(world.company), pending, None)]

  async def test_leaves_the_vat_to_a_person_while_the_settlement_is_not_accepted_as_a_vat_invoice_then_books_the_choice(self, world: World) -> None:
    assert SETTLEMENT_VAT_INVOICE_ACCEPTED is False
    settlement = await world.stored()
    blocked = await world.book_payout(settlement, world.user, vat_invoice_accepted=None)
    assert blocked == {
      "ok": False,
      "outcome": "needs_mapping",
      "reason": "vat_unconfirmed",
      "issues": [{"reason": "vat_unconfirmed", "position": 2}],
    }
    assert await world.payout_vouchers() == []
    assert_matches(await world.settlement(settlement), {"status": "needs_mapping", "needs_mapping_reason": "vat_unconfirmed", "booking_lease_until": None})

    await world.place_vat("6062")
    booked = await world.book_payout(settlement, world.user, vat_invoice_accepted=None)
    assert [account for account, *_ in await world.entry_lines(booked["journalEntryId"])] == ["1930", "1689", "6062", "6062"]

  async def test_refuses_a_payout_that_seems_booked_by_hand_already(self, world: World) -> None:
    await world.bank_row(day=date(2026, 10, 3), journal_entry_id=await world.payout_entry())
    assert_matches(await world.book_payout(await world.stored()), {"outcome": "needs_mapping", "reason": "possible_duplicate"})
    assert await world.payout_vouchers() == []

  async def test_sees_a_payout_booked_by_hand_through_a_voucher_link(self, world: World) -> None:
    bulk, row = await world.payout_entry(), await world.bank_row(day=date(2026, 10, 3))
    await link(world.session, Books(world.user, world.company, world.seeded.fiscal_period_id, uuid4()), UUID(row), bulk, Decimal("843.75"))
    settlement = await world.stored()
    assert await find_hand_booked_payout(world.session, await world.settlement(settlement)) == str(bulk)
    assert_matches(await world.book_payout(settlement), {"outcome": "needs_mapping", "reason": "possible_duplicate"})
    assert await world.payout_vouchers() == []

  async def test_is_not_fooled_by_an_unbooked_bank_row_or_another_amount(self, world: World) -> None:
    await world.bank_row(day=date(2026, 10, 3), description="PAYOUT 7731")
    await world.bank_row(day=date(2026, 10, 3), description="PAYOUT 7731", amount="843.70", journal_entry_id=await world.payout_entry())
    assert (await world.book_payout(await world.stored()))["ok"]

  async def test_needs_a_person_when_no_open_fiscal_period_covers_the_payout_day(self, world: World) -> None:
    settlement = await world.stored(world.provider_settlement(paymentDate="2027-01-02"))
    assert_matches(await world.book_payout(settlement), {"outcome": "needs_mapping", "reason": "no_fiscal_period"})

  async def test_waits_for_a_document_the_provider_has_not_written_yet_without_changing_the_status(self, world: World) -> None:
    world.provider.errors["settlement_document"] = [CollectionsError("no document yet", code="CONNECTOR_UPSTREAM_ERROR", retryable=True)]
    settlement = await world.stored()
    assert await world.book_payout(settlement) == {"ok": False, "outcome": "document_unavailable"}
    assert_matches(await world.settlement(settlement), {"status": "received", "booking_lease_until": None})
    assert await world.payout_vouchers() == []

  async def test_a_document_the_provider_will_never_give_waits_for_a_person(self, world: World) -> None:
    world.provider.errors["settlement_document"] = [CollectionsError("gone", code="CONNECTOR_NOT_FOUND", retryable=False)]
    assert_matches(await world.book_payout(await world.stored()), {"outcome": "needs_mapping", "reason": "document_unavailable"})

  async def test_maps_an_account_missing_from_the_chart_to_needs_mapping(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def missing(*_: Any, **__: Any) -> Any:
      raise AccountsNotInChartError(["6062"])

    monkeypatch.setattr(posting_port, "post_journal_entry", missing)
    settlement = await world.stored()
    assert_matches(await world.book_payout(settlement), {"outcome": "needs_mapping", "reason": "account_not_in_chart"})
    # The archived PDF is kept for the next attempt.
    assert (await world.settlement(settlement))["document_attachment_id"]

  async def test_books_with_the_pdf_another_booking_archived_between_the_read_and_the_claim(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def missing(*_: Any, **__: Any) -> Any:
      raise AccountsNotInChartError(["6062"])

    settlement = await world.stored()
    load = collections_settlements.load_settlement
    held: list[Row] = []

    async def overtaken(*args: Any) -> Row | None:
      row = await load(*args)
      monkeypatch.setattr(collections_settlements, "load_settlement", load)
      with monkeypatch.context() as patched:
        patched.setattr(posting_port, "post_journal_entry", missing)
        assert_matches(await world.book_payout(settlement), {"outcome": "needs_mapping", "reason": "account_not_in_chart"})
      held.append(await world.settlement(settlement))
      return row

    monkeypatch.setattr(collections_settlements, "load_settlement", overtaken)
    assert (await world.book_payout(settlement))["ok"]
    [first] = held
    assert first["document_attachment_id"]
    assert_matches(await world.settlement(settlement), {"status": "booked", "document_attachment_id": first["document_attachment_id"]})
    assert len(world.provider.sent("settlement_document")) == len(world.archived) == 1

  async def test_a_lock_on_the_payout_day_waits_for_a_person(self, world: World) -> None:
    settlement = await world.stored()
    await upsert_settings(world.session, world.company, world.user, bookkeeping_locked_through=date(2026, 10, 31))
    assert_matches(await world.book_payout(settlement), {"outcome": "needs_mapping", "reason": "period_locked"})

  @pytest.mark.parametrize(("message", "reason"), [("Period 2026 is locked", "period_locked"), ("the write was blocked", None)])
  async def test_reads_a_lock_from_the_refusals_words_and_hands_any_other_failure_on(
    self, world: World, monkeypatch: pytest.MonkeyPatch, message: str, reason: str | None
  ) -> None:
    async def refused(*_: Any, **__: Any) -> Any:
      raise RuntimeError(message)

    monkeypatch.setattr(posting_port, "post_journal_entry", refused)
    settlement = await world.stored()
    if reason is None:
      with pytest.raises(RuntimeError, match=message):
        await world.book_payout(settlement)
      assert_matches(await world.settlement(settlement), {"status": "received", "booking_lease_until": None})
    else:
      assert_matches(await world.book_payout(settlement), {"outcome": "needs_mapping", "reason": reason})

  async def test_finishes_a_payout_whose_voucher_exists_without_a_second_voucher(self, world: World) -> None:
    settlement = await world.stored()
    earlier = await world.earlier_voucher(settlement)
    # The earlier run archived the PDF and died before linking it to its voucher.
    document = await world.document()
    await world.set("collection_settlements", settlement, document_attachment_id=UUID(document))
    assert_matches(await world.book_payout(settlement), {"ok": True, "journalEntryId": earlier, "alreadyBooked": True})
    assert [entry["id"] for entry in await world.payout_vouchers()] == [earlier]
    assert (await world.documents())[document] == earlier
    assert_matches(await world.settlement(settlement), {"status": "booked", "journal_entry_id": earlier})

  async def test_finishes_a_payout_whose_voucher_exists_even_when_it_can_no_longer_be_planned(self, world: World) -> None:
    settlement = await world.stored()
    earlier = await world.earlier_voucher(settlement)
    result = await world.book_payout(settlement, vat_invoice_accepted=None)
    assert_matches(result, {"ok": True, "journalEntryId": earlier, "alreadyBooked": True})
    # Without a plan nothing says which collected payments it settled.
    assert (await world.row(world.payment))["settlement_id"] is None

  async def test_does_not_relink_a_document_already_on_the_payout_voucher(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_: Any, **__: Any) -> None:
      raise AssertionError("linked again")

    settlement = await world.stored()
    earlier = await world.earlier_voucher(settlement)
    document = await world.document(voucher=earlier)
    await world.set("collection_settlements", settlement, document_attachment_id=UUID(document))
    monkeypatch.setattr("api.invoices.collections_underlag.document_service.link_to_journal_entry", never)
    assert_matches(await world.book_payout(settlement), {"ok": True, "journalEntryId": earlier, "alreadyBooked": True})

  async def test_answers_a_booked_payout_a_payout_in_flight_and_a_failed_payout_without_booking(self, world: World, user: User) -> None:
    settlement = await world.stored()
    entry = (await world.book_payout(settlement))["journalEntryId"]
    assert await world.book_payout(settlement) == {"ok": True, "journalEntryId": entry, "alreadyBooked": True, "acknowledged": True}

    busy = await world.stored(world.provider_settlement(settlementRef="7733"))
    await world.set("collection_settlements", busy, booking_lease_until=NOW + timedelta(minutes=1))
    assert await world.book_payout(busy) == {"ok": False, "outcome": "busy"}

    failed = await world.stored(world.provider_settlement(settlementRef="7734", statusOk=False))
    assert await world.book_payout(failed) == {"ok": False, "outcome": "not_bookable"}
    other = await make_company(world.session, user, active=False)
    assert await world.book_payout(settlement, company=other) == {"ok": False, "outcome": "not_found"}
    assert len(await world.payout_vouchers()) == 1

  async def test_takes_over_a_lease_that_has_run_out(self, world: World) -> None:
    settlement = await world.stored()
    await world.set("collection_settlements", settlement, booking_lease_until=NOW - timedelta(seconds=1))
    assert (await world.book_payout(settlement))["ok"]

  @pytest.mark.usefixtures("_sessions")
  async def test_keeps_the_booking_when_the_provider_does_not_take_the_mark_yet_the_sync_run_tells_it_later(self, world: World) -> None:
    world.provider.errors["mark_settlement_booked"] = [CollectionsError("down", **cast(Any, UNREACHABLE))]
    settlement = await world.stored()
    assert_matches(await world.book_payout(settlement), {"ok": True, "acknowledged": False})
    assert_matches(await world.settlement(settlement), {"status": "booked", "provider_acknowledged_at": None})

    assert await sync(world) == {**NOTHING, "acknowledged": 1}
    assert (await world.settlement(settlement))["provider_acknowledged_at"] == NOW_ISO
    assert world.provider.sent("settlements") == []


@pytest.mark.asyncio
class TestTheArchivedDocument:
  async def test_archives_the_pdf_the_provider_sent_and_refuses_one_that_does_not_match_its_checksum(
    self, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    uploads: list[Any] = []

    async def upload(_session: AsyncSession, *args: Any) -> dict[str, Any]:
      uploads.append(args)
      return {"id": UNKNOWN}

    monkeypatch.setattr(collections_settlements, "upload_document", upload)
    archive = SettlementServiceDeps().archive_document
    document = fake_pdf_document("Avrakning-7731.pdf")
    assert await archive(world.session, company_id=world.company, user_id=world.user, document=document) == UNKNOWN
    [(user_id, company_id, file, metadata)] = uploads
    assert (user_id, company_id, metadata) == (world.user, world.company, {"upload_source": "system", "extractionOwner": "none"})
    assert (file["name"], file["type"], file["buffer"][:5]) == ("Avrakning-7731.pdf", "application/pdf", b"%PDF-")
    with pytest.raises(RuntimeError, match="checksum"):
      await archive(world.session, company_id=world.company, user_id=world.user, document={**document, "sha256": "0" * 64})
    assert len(uploads) == 1


@pytest.mark.asyncio
class TestPreviewSettlementVoucher:
  async def test_answers_the_voucher_the_booking_posts_and_writes_claims_and_books_nothing(self, world: World, user: User) -> None:
    settlement = await world.stored()
    before = (await world.settlement(settlement), await world.lines(), await world.row(world.payment))
    preview = await world.preview(settlement)
    assert (await world.settlement(settlement), await world.lines(), await world.row(world.payment)) == before
    assert before[0]["status"] == "received"
    assert world.collected_bookings == []

    booked = await world.book_payout(settlement, world.user)
    assert voucher_lines(preview) == await world.entry_lines(booked["journalEntryId"])
    other = await make_company(world.session, user, active=False)
    assert await preview_settlement_voucher(world.session, other, settlement) is None

  async def test_counts_pending_collected_payments_as_booked_and_applies_choices_without_recording_them(self, world: World) -> None:
    await world.set("collection_collected_payments", world.payment, status="pending", journal_entry_id=None, invoice_payment_id=None, booked_at=None)
    settlement = await world.stored()
    plain = await world.preview(settlement, accepted=None)
    assert isinstance(plain, SettlementHeld)
    assert plain.reason == "vat_unconfirmed"

    chosen = await world.preview(settlement, [{"position": 2, "accountNumber": "6062"}], accepted=None)
    assert voucher_lines(chosen) == amounts(("1930", 843.75, 0), ("1689", 0, 1000), ("6062", 125, 0), ("6062", 31.25, 0))
    assert_matches((await world.lines())[2], {"account_number": None, "account_chosen_by": None})
    assert_matches(await world.row(world.payment), {"status": "pending", "settlement_id": None})
    assert world.collected_bookings == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_sessions")
class TestRunSettlementSync:
  async def test_makes_no_provider_call_on_a_dark_installation(self, session: AsyncSession) -> None:
    provider = Provider()
    assert await run_settlement_sync(import_all=True, deps=SettlementServiceDeps(now=NOW, adapter_for=lambda _: cast(Any, provider))) == NOTHING
    assert provider.calls == []

  async def test_imports_once_a_night_and_books_automatically_only_where_the_company_turned_it_on(self, world: World) -> None:
    world.provider.offered = [world.provider_settlement()]
    assert await sync(world, import_all=True) == {**NOTHING, "imported": 1}
    assert await world.payout_vouchers() == []

    await world.set("collection_connections", world.connection, auto_book_settlements=True)
    assert await sync(world, import_all=True) == {**NOTHING, "booked": 1}
    [entry] = await world.payout_vouchers()
    assert entry["user_id"] == str(world.user)
    assert (await world.settlements())[0]["booked_by"] is None

  async def test_counts_a_failing_connection_and_goes_on(self, world: World) -> None:
    world.provider.errors["settlements"] = [CollectionsError("down", **cast(Any, UNREACHABLE))]
    assert await sync(world, import_all=True) == {**NOTHING, "failed": 1}

  async def test_counts_a_booking_that_fails_and_leaves_the_payout_for_the_next_run(self, world: World) -> None:
    await world.set("collection_connections", world.connection, auto_book_settlements=True)
    world.provider.offered = [world.provider_settlement()]
    world.copy_errors = [RuntimeError("storage down")]
    assert await sync(world, import_all=True) == {**NOTHING, "imported": 1, "failed": 1}
    assert_matches((await world.settlements())[0], {"status": "received", "booking_lease_until": None})
    assert await sync(world, import_all=True) == {**NOTHING, "booked": 1}

  @pytest.mark.parametrize(("ended", "imported"), [(NOW - timedelta(days=180), 1), (NOW - timedelta(days=190), 0)])
  async def test_still_reads_the_payouts_of_a_connection_ended_in_the_last_half_year(self, world: World, ended: datetime, imported: int) -> None:
    await world.set("collection_cases", world.case, stage="closed_paid", is_open=False, close_reason="paid", closed_at=ended)
    await world.set("collection_connections", world.connection, state="disconnected", ended_at=ended)
    world.provider.offered = [world.provider_settlement()]
    assert await sync(world, import_all=True) == {**NOTHING, "imported": imported}


@pytest.mark.asyncio
class TestResolvePossibleDuplicate:
  async def held_as_duplicate(self, world: World) -> str:
    await world.bank_row(day=date(2026, 10, 3), journal_entry_id=await world.payout_entry())
    settlement = await world.stored()
    assert_matches(await world.book_payout(settlement), {"outcome": "needs_mapping", "reason": "possible_duplicate"})
    return settlement

  async def test_books_a_payout_a_person_confirms_is_not_a_duplicate_and_does_not_ask_again(self, world: World) -> None:
    settlement = await self.held_as_duplicate(world)
    result = await world.resolve(settlement, "not_duplicate")
    [entry] = await world.payout_vouchers()
    assert_matches(result, {"ok": True, "resolution": "not_duplicate"})
    assert_matches(result["booking"], {"ok": True, "journalEntryId": entry["id"]})
    assert_matches(await world.settlement(settlement), {"status": "booked", "duplicate_cleared_by": str(world.user), "duplicate_cleared_at": NOW_ISO})

  async def test_marks_a_payout_handled_elsewhere_as_ignored_with_the_reason_and_never_books_it(self, world: World) -> None:
    settlement = await self.held_as_duplicate(world)
    assert await world.resolve(settlement, "handled_elsewhere", "  Bokförd för hand på A 112  ") == {"ok": True, "resolution": "handled_elsewhere"}
    assert_matches(
      await world.settlement(settlement),
      {"status": "ignored", "ignored_reason": "Bokförd för hand på A 112", "ignored_by": str(world.user), "ignored_at": NOW_ISO},
    )
    assert await world.payout_vouchers() == []
    assert await world.book_payout(settlement, world.user) == {"ok": False, "outcome": "not_bookable"}

  async def test_marks_a_claim_the_books_do_not_know_as_handled_elsewhere_but_never_books_it_as_not_a_duplicate(self, world: World) -> None:
    settlement = await world.stored()
    await world.set("collection_settlements", settlement, status="needs_mapping", needs_mapping_reason="unknown_case")
    assert await world.resolve(settlement, "not_duplicate") == {"ok": False, "outcome": "not_possible_duplicate"}
    reason = "Ärendet skickades direkt till inkassobolaget"
    assert await world.resolve(settlement, "handled_elsewhere", reason) == {"ok": True, "resolution": "handled_elsewhere"}
    assert_matches(await world.settlement(settlement), {"status": "ignored", "ignored_reason": reason, "ignored_by": str(world.user)})
    assert await world.payout_vouchers() == []

  async def test_refuses_a_payout_not_held_as_a_possible_duplicate_an_empty_reason_and_a_booking_in_flight(self, world: World) -> None:
    received = await world.stored()
    assert await world.resolve(received, "not_duplicate") == {"ok": False, "outcome": "not_possible_duplicate"}
    assert await world.resolve(UNKNOWN, "not_duplicate") == {"ok": False, "outcome": "not_found"}
    await world.bank_row(day=date(2026, 10, 3), description="PAYOUT 7731", journal_entry_id=await world.payout_entry())
    await world.book_payout(received)
    assert await world.resolve(received, "handled_elsewhere", "   ") == {"ok": False, "outcome": "invalid_reason"}
    assert await world.resolve(received, "handled_elsewhere", "x" * 501) == {"ok": False, "outcome": "invalid_reason"}
    await world.set("collection_settlements", received, booking_lease_until=NOW + timedelta(minutes=1))
    assert await world.resolve(received, "not_duplicate") == {"ok": False, "outcome": "busy"}
    assert_matches(await world.settlement(received), {"status": "needs_mapping", "duplicate_cleared_at": None})


@pytest.mark.asyncio
@pytest.mark.usefixtures("_sessions")
class TestThePayoutBankRow:
  async def test_links_the_bank_row_to_the_payout_voucher_and_clears_its_invoice_hint(self, world: World) -> None:
    row = await world.bank_row()
    await world.set("transactions", row, potential_invoice_id=UUID(world.invoice))
    await world.bank_row(amount=900)
    await world.bank_row(day=date(2026, 10, 8))
    settlement = await world.stored()
    entry = (await world.book_payout(settlement, world.user))["journalEntryId"]
    assert world.bank_links == [(str(world.user), {"transactionId": row, "journalEntryId": entry})]
    assert_matches(await world.settlement(settlement), {"status": "booked", "bank_transaction_id": row})
    assert_matches(await world.transaction(row), {"journal_entry_id": entry, "potential_invoice_id": None})

  async def test_links_only_a_bank_row_of_the_account_the_payout_voucher_debits(self, world: World) -> None:
    # The same payout text and amount on another bank account: never this voucher's row.
    await world.bank_row(cash_account_id=await insert_cash_account(world.session, world.company, "1940"))
    settlement = await world.stored()
    entry = (await world.book_payout(settlement, world.user))["journalEntryId"]
    assert world.bank_links == []

    # The row on the payout account's bank account is linked on the next run; the other is left alone.
    row = await world.bank_row(cash_account_id=await insert_cash_account(world.session, world.company, "1930"))
    assert await sync(world) == {**NOTHING, "bankLinked": 1}
    assert world.bank_links == [(str(world.user), {"transactionId": row, "journalEntryId": entry})]
    assert (await world.settlement(settlement))["bank_transaction_id"] == row

  async def test_leaves_two_candidate_rows_to_a_person_and_the_booking_stands_when_the_link_is_refused(self, world: World) -> None:
    await world.bank_row()
    twin = await world.bank_row()
    settlement = await world.stored()
    assert (await world.book_payout(settlement, world.user))["ok"]
    booked = await world.settlement(settlement)
    assert await link_payout_bank_row(world.session, booked, str(world.user), world.deps()) == "ambiguous"
    assert world.bank_links == []
    assert booked["bank_transaction_id"] is None

    await world.set("transactions", twin, amount=Decimal(1))
    world.bank_link_answers = [{"ok": False, "code": "LINK_TX_TX_ALREADY_LINKED"}]
    assert await sync(world) == NOTHING
    assert len(world.bank_links) == 1
    assert_matches(await world.settlement(settlement), {"status": "booked", "bank_transaction_id": None})

  async def test_finds_the_row_of_a_payout_without_a_reference_by_the_provider_name_never_by_the_amount_alone(self, world: World) -> None:
    await world.bank_row(description="Insättning Tolvan Tolvansson")
    row = await world.bank_row(day=date(2026, 10, 3), description="BG ACME INKASSO AB")
    settlement = await world.stored(world.provider_settlement(bankReference=None))
    assert (await world.settlement(settlement))["bank_reference"] is None
    entry = (await world.book_payout(settlement, world.user))["journalEntryId"]
    assert world.bank_links == [(str(world.user), {"transactionId": row, "journalEntryId": entry})]

  async def test_sees_a_payout_without_a_reference_already_booked_by_hand_from_the_provider_name(self, world: World) -> None:
    manual = await world.payout_entry()
    await world.bank_row(description="BG ACME INKASSO AB", journal_entry_id=manual)
    settlement = await world.stored(world.provider_settlement(bankReference=None))
    assert await find_hand_booked_payout(world.session, await world.settlement(settlement)) == str(manual)
    assert_matches(await world.book_payout(settlement), {"outcome": "needs_mapping", "reason": "possible_duplicate"})
    assert await world.payout_vouchers() == []

  async def test_links_a_bank_row_that_reached_the_bank_feed_after_the_booking_on_a_later_sync_run(self, world: World) -> None:
    settlement = await world.stored()
    await world.book_payout(settlement, world.user)
    assert world.bank_links == []
    row = await world.bank_row()
    assert await sync(world) == {**NOTHING, "bankLinked": 1}
    assert (await world.settlement(settlement))["bank_transaction_id"] == row
    assert await sync(world) == NOTHING
    assert len(world.bank_links) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("_sessions")
class TestTheRunBudget:
  async def unacknowledged(self, world: World) -> None:
    settlement = await world.stored()
    await world.book_payout(settlement, world.user)
    await world.set("collection_settlements", settlement, provider_acknowledged_at=None)
    world.provider.calls.clear()

  async def test_starts_nothing_once_the_budget_is_spent_and_counts_what_waits_for_the_next_run(self, world: World) -> None:
    await world.set("collection_connections", world.connection, auto_book_settlements=True)
    await self.unacknowledged(world)
    await world.bank_row(description="PAYOUT 7731")
    assert await sync(world, import_all=True, budget_ms=0, clock=lambda: 1000) == {**NOTHING, "deferred": 3}
    assert world.provider.calls == []
    assert world.bank_links == []

  async def test_stops_between_steps_when_the_budget_runs_out_midway(self, world: World) -> None:
    await self.unacknowledged(world)
    elapsed = 0

    def advance() -> None:
      nonlocal elapsed
      elapsed += 10

    # Every acknowledgement takes 10 ms of the 5 ms budget: the first one runs, nothing after it.
    world.provider.on_mark = advance
    # Deferred: the bank row lookup of the booked payout and the connection's import.
    assert await sync(world, import_all=True, budget_ms=5, clock=lambda: elapsed) == {**NOTHING, "acknowledged": 1, "deferred": 2}
    assert world.provider.sent("settlements") == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("_sessions")
class TestTheProvidersTestPayouts:
  """The provider's test payouts of 2026-10-14 (settlement-samples.ts), imported and booked."""

  async def offer(self, world: World, ref: str) -> None:
    """A sample payout on the world's case and invoice, whose capital the world's collected payment booked."""
    [sample] = [s for s in SAMPLES if s["settlementRef"] == ref]
    principal = sum_ore([line["amount"] for line in sample["lines"] if line["kind"] == "principal"])
    await world.set("collection_collected_payments", world.payment, capital_paid=principal, total=principal, to_agency=0)
    await world.set("collection_connections", world.connection, auto_book_settlements=True)
    world.provider.offered = [{**sample, "lines": [{**line, "caseRef": "claim-1", "invoiceRef": world.invoice} for line in sample["lines"]]}]

  async def test_a_payout_of_principal_only_books_on_its_own_and_the_payout_line_is_stored_never_booked(self, world: World) -> None:
    await self.offer(world, "1000000216")
    assert await sync(world, import_all=True, vat_invoice_accepted=None) == {**NOTHING, "imported": 1, "booked": 1}
    [entry] = await world.payout_vouchers()
    assert await world.entry_lines(entry["id"]) == amounts(("1930", 12500, 0), ("1689", 0, 12500))
    assert [[line[k] for k in ("kind", "in_payout", "amount", "case_id", "booked")] for line in await world.lines()] == [
      ["principal", True, 12500, world.case, True],
      ["informational", False, 12500, world.case, False],
    ]
    assert (await world.row(world.payment))["settlement_id"] == (await world.settlements())[0]["id"]

  @pytest.mark.parametrize(("vat_registered", "account"), [(True, "2641"), (False, "6062")])
  async def test_the_vat_pair_waits_for_a_person_even_with_automatic_booking_on_then_books_as_chosen(
    self, world: World, vat_registered: bool, account: str
  ) -> None:
    await upsert_settings(world.session, world.company, world.user, vat_registered=vat_registered)
    await self.offer(world, "1000000220")
    assert await sync(world, import_all=True, vat_invoice_accepted=None) == {**NOTHING, "imported": 1, "needsMapping": 1}
    assert await world.payout_vouchers() == []
    [settlement] = await world.settlements()
    assert_matches(settlement, {"status": "needs_mapping", "needs_mapping_reason": "vat_unconfirmed"})

    await world.place_vat(account)
    booked = await world.book_payout(settlement["id"], world.user, vat_invoice_accepted=None)
    assert await world.entry_lines(booked["journalEntryId"]) == amounts(("1930", 1890, 0), ("1689", 0, 1900), (account, 50, 0), (account, 0, 40))


@dataclass
class Merged:
  """The company's invoices of the merged case: the parent (its first invoice) and the two children, with their cases."""

  world: World
  invoices: dict[str, str]
  cases: dict[str, str]

  def sample(self) -> dict[str, Any]:
    """The sample with the company's own invoice ids in place of the test environment's refs."""

    def own(ref: str) -> str:
      return self.invoices.get(ref.removeprefix("qa-settle-inv-20261014-"), ref)

    lines = [
      {**line, "invoiceRef": own(line["invoiceRef"]) if line["invoiceRef"] else None, "originalInvoiceRefs": [own(ref) for ref in line["originalInvoiceRefs"]]}
      for line in MULTI_CLAIM["lines"]
    ]
    return {**MULTI_CLAIM, "lines": lines}

  async def collect(self, number: str, capital: int) -> str:
    return await self.world.booked_capital(self.cases[number], self.invoices[number], capital, f"pay-{number}")

  async def stored(self) -> list[list[Any]]:
    return [[line[k] for k in ("position", "kind", "case_id", "invoice_id", "original_invoice_ids")] for line in await self.world.lines()]


@pytest_asyncio.fixture
async def merged(world: World) -> Merged:
  invoices = {number: await world.add_invoice(f"30{number}", amount) for number, amount in (("11", 4000), ("12", 1500), ("13", 2500))}
  cases = {number: await world.add_case(invoices[number], ref) for number, ref in (("11", "205627"), ("12", "205628"), ("13", "205629"))}
  return Merged(world, invoices, cases)


@pytest.mark.asyncio
class TestThePayoutOverSeveralClaims:
  async def test_places_the_merged_cases_capital_on_its_own_invoices_and_holds_foreign_claims_for_a_person(self, world: World, merged: Merged) -> None:
    payments = [await merged.collect("13", 2500), await merged.collect("12", 1500)]
    settlement = await world.stored(merged.sample())
    originals = list(merged.invoices.values())
    assert await merged.stored() == [
      [0, "principal", merged.cases["13"], merged.invoices["13"], []],
      [1, "principal", merged.cases["12"], merged.invoices["12"], []],
      # The claims the provider's staff created: no case and no invoice of the company's.
      [2, "principal", None, None, []],
      [3, "principal", None, None, []],
      [4, "cost_refund_to_creditor", None, None, []],
      [5, "informational", None, None, originals],
      [6, "informational", None, None, []],
      [7, "informational", None, None, []],
      [8, "agency_fee_vat", None, None, originals],
      [9, "agency_fee_vat", None, None, originals],
    ]
    booked = await world.book_payout(settlement, world.user, vat_invoice_accepted=None)
    assert_matches(booked, {"ok": False, "outcome": "needs_mapping", "reason": "unknown_case"})
    assert await world.payout_vouchers() == []
    assert_matches(await world.settlement(settlement), {"status": "needs_mapping", "needs_mapping_reason": "unknown_case"})

    # A person placing the VAT pair does not place capital the company has no case for.
    choices = [{"position": 8, "accountNumber": "2641"}, {"position": 9, "accountNumber": "2641"}]
    preview = await world.preview(settlement, choices, accepted=None)
    assert isinstance(preview, SettlementHeld)
    assert (preview.reason, [(i.reason, i.position) for i in preview.issues]) == ("unknown_case", [("unknown_case", 2), ("unknown_case", 3)])
    assert [(await world.row(payment))["settlement_id"] for payment in payments] == [None, None]

  async def test_capital_paid_on_the_parent_invoice_itself_is_placed_on_the_parents_case_never_on_its_children(self, world: World, merged: Merged) -> None:
    payments = [await merged.collect("11", 4000), await merged.collect("12", 1500)]
    lines = merged.sample()["lines"]
    parent_capital = {**lines[0], "amount": 4000, "caseRef": "205627", "invoiceRef": merged.invoices["11"]}
    payout_lines = [parent_capital, lines[1], {**lines[5], "amount": 5500}]
    settlement = await world.stored({**merged.sample(), "settlementRef": "1000000225-parent", "amount": 5500, "lines": payout_lines})
    assert await merged.stored() == [
      [0, "principal", merged.cases["11"], merged.invoices["11"], []],
      [1, "principal", merged.cases["12"], merged.invoices["12"], []],
      [2, "informational", None, None, list(merged.invoices.values())],
    ]
    booked = await world.book_payout(settlement, world.user)
    assert await world.entry_lines(booked["journalEntryId"]) == amounts(("1930", 5500, 0), ("1689", 0, 4000), ("1689", 0, 1500))
    assert [(await world.row(payment))["settlement_id"] for payment in payments] == [settlement, settlement]
