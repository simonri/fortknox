"""The world the collections library's tests run in (src/lib/collections/__tests__/{case-fixtures,batch-fixtures,memory-supabase}.ts)
in the migrated database: a company with an active fake collections connection, one overdue delivered business invoice, a fresh bank
and the fake provider on an injectable clock."""

import copy
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent import daily_batch_staging
from api.agent import service as agent_service
from api.invoices.collections_adapters.fake import FakeCollectionsAdapter, FakeCollectionsStore
from api.invoices.collections_autopilot import gather_daily_batch, stage_daily_batch
from api.invoices.collections_bank_sweep import SweepDeps
from api.invoices.collections_case import apply_case_snapshot, load_open_case_for_invoice
from api.invoices.collections_connection import load_live_connection
from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_flags import CollectionsEnv, CollectionsGateFacts
from api.invoices.collections_port import Answer, CollectionsCallContext, Input
from api.invoices.collections_rows import Row, insert_row, read_row, read_rows
from api.models.platform import CollectionCase
from api.tests.fixtures.pg import insert_cash_account, insert_transaction
from api.tests.invoicing.collections_fakes import CONNECT_FIXTURES
from api.tests.invoicing.conftest import insert_customer, insert_document, insert_invoice
from api.tests.ledger.owner_fakes import fake_if_stubbed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

OPENED_AT = datetime(2026, 10, 6, 8, tzinfo=UTC)
MINUTE_MS = 60_000
INVOICE_NUMBER = "20261042"
CUSTOMER_NAME = "Kundbolaget Norr AB"

ENV_ON: CollectionsEnv = {"enabled": True, "pilot": "*", "ladderEnabled": False, "deliveryEnabled": False, "fakeAdapterRequested": False}
LADDER_ENV: CollectionsEnv = {**ENV_ON, "ladderEnabled": True}


def retryable_error(code: str = "CONNECTOR_UNREACHABLE") -> CollectionsError:
  return CollectionsError("Connector openCase: could not reach the service", code=code, retryable=True)


class RecordingAdapter(FakeCollectionsAdapter):
  """The fake provider, with the calls it received and what its next case actions fail with."""

  def __init__(self, world: "CaseWorld") -> None:
    super().__init__(now=lambda: world.now, minute_ms=MINUTE_MS, store=FakeCollectionsStore())
    self.calls: list[tuple[str, Input]] = []
    self.failures: list[Exception] = []

  async def open_case(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    self.calls.append(("open_case", request))
    return await super().open_case(ctx, request)

  async def case_action(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    self.calls.append(("case_action", request))
    if self.failures:
      raise self.failures.pop(0)
    return await super().case_action(ctx, request)


@dataclass
class CaseWorld:
  session: AsyncSession
  company: UUID
  user: UUID
  now: datetime = OPENED_AT
  invoice: str = ""
  customer: str = ""
  cash_account: str = ""
  bank: str = ""
  adapter: RecordingAdapter = field(init=False)

  def __post_init__(self) -> None:
    self.adapter = RecordingAdapter(self)

  async def run(self, sql: str, **params: Any) -> None:
    await self.session.execute(text(sql), {**params})

  async def set(self, table: str, row_id: str, **values: Any) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in values)
    await self.run(f"UPDATE {table} SET {sets} WHERE id = CAST(:row_id AS uuid)", row_id=row_id, **values)

  async def connection(self) -> Row:
    row = await load_live_connection(self.session, self.company)
    assert row is not None
    return row

  async def case(self, case_id: str) -> Row:
    row = await read_row(self.session, "SELECT * FROM collection_cases WHERE id = CAST(:i AS uuid)", i=case_id)
    assert row is not None
    return row

  async def hits(self) -> list[Row]:
    return await read_rows(self.session, "SELECT * FROM collection_sweep_hits WHERE company_id = :c ORDER BY transaction_date, id", c=self.company)

  async def events(self, kind: str) -> list[Row]:
    return await read_rows(
      self.session, "SELECT * FROM collection_case_events WHERE company_id = :c AND kind = :k ORDER BY occurred_at, created_at, id", c=self.company, k=kind
    )

  async def batches(self) -> list[Row]:
    return await read_rows(
      self.session,
      "SELECT * FROM pending_operations WHERE company_id = :c AND operation_type = 'collections_daily_batch' ORDER BY created_at",
      c=self.company,
    )

  async def bank_row(self, *, amount: Any = 1250, day: str = "2026-10-05", description: str = "Inbetalning", **values: Any) -> str:
    row_id = str(
      await insert_transaction(
        self.session, self.company, self.user, amount=Decimal(str(amount)), transaction_date=date.fromisoformat(day), description=description
      )
    )
    if values:
      await self.set("transactions", row_id, **values)
    return row_id

  async def open_case(self) -> Row:
    """What openCollectionCase leaves (open-case.ts is invoicing.api.18): the case row and the provider's first snapshot."""
    connection = await self.connection()
    case_id = str(uuid4())
    request = copy.deepcopy(CONNECT_FIXTURES["openCase"]["request"])
    request.update(idempotencyKey=case_id, startStep="reminder", priorPayments=[])
    request["invoice"].update(ref=self.invoice, claimAmount=1250, claimRemaining=1250)
    row = await insert_row(
      self.session,
      CollectionCase,
      {
        "id": case_id,
        "company_id": str(self.company),
        "invoice_id": self.invoice,
        "connection_id": connection["id"],
        "origin": "handover",
        "start_step": "reminder",
        "submission_status": "preparing",
        "stage": "reminder",
        "claim_amount": Decimal(1250),
        "bank_check": {"outcome": "pass", "dismissed": []},
        "opened_by": str(self.user),
        "opened_at": self.now.isoformat(),
      },
    )
    receipt = await self.adapter.open_case(CollectionsCallContext(str(self.company), connection["connection_handle"]), request)
    return (await apply_case_snapshot(self.session, row, receipt["case"], now=self.now, user_id=self.user)).row

  async def case_after(self, minutes: int) -> Row:
    """The case as a refresh reads it that many minutes (days of the provider's) after the handover."""
    row = await self.open_case()
    self.now = OPENED_AT + timedelta(minutes=minutes)
    connection = await self.connection()
    snapshot = await self.adapter.get_case(CollectionsCallContext(str(self.company), connection["connection_handle"]), {"caseRef": row["provider_case_ref"]})
    await apply_case_snapshot(self.session, row, snapshot, now=self.now)
    current = await load_open_case_for_invoice(self.session, self.company, self.invoice)
    assert current is not None
    return current

  def sweep_deps(self, now: datetime | None = None) -> SweepDeps:
    return SweepDeps(session=self.session, now=lambda: now or self.now, adapter_for=lambda _route: self.adapter)

  def facts(self, *, capability: bool = True, ladder_mode: Any = "staged") -> CollectionsGateFacts:
    return {
      "companyId": str(self.company),
      "capability": capability,
      "sandbox": False,
      "connection": {
        "route": "fake",
        "state": "active",
        "subStatus": None,
        "health": "ok",
        "distributionEnabled": False,
        "ladderMode": ladder_mode,
        "displayName": "Acme Inkasso",
      },
      "obligations": {"openCases": 0, "unbookedCollectedPayments": 0, "unbookedSettlements": 0},
    }

  async def gather(self) -> Any:
    return await gather_daily_batch(self.session, self.company, connection=await self.connection(), features=None, now=self.now)

  async def stage(self) -> dict[str, Any]:
    return await stage_daily_batch(self.session, self.company, connection=await self.connection(), features=None, now=self.now)


async def insert_connection(session: AsyncSession, company_id: UUID, user_id: UUID, **values: Any) -> str:
  row: Mapping[str, Any] = {
    "id": uuid4(),
    "company_id": company_id,
    "user_id": user_id,
    "route": "fake",
    "provider_ref": "acme-inkasso",
    "display_name": "Acme Inkasso",
    "connection_handle": f"fake-connection-{company_id}",
    "state": "active",
    "activated_at": OPENED_AT,
    "catalogue_terms_version": "fake-2026-10",
    "consented_by": user_id,
    "consented_at": OPENED_AT - timedelta(days=5),
    "ladder_mode": "staged",
    "ladder_days_after_due": 10,
    "ladder_enabled_by": user_id,
    "ladder_enabled_at": OPENED_AT - timedelta(days=5),
    # The company's terms state a reminder fee, so a handover may start with a reminder.
    "reminder_fee_terms_since": date(2026, 1, 1),
    **values,
  }
  await session.execute(text(f"INSERT INTO collection_connections ({', '.join(row)}) VALUES ({', '.join(f':{k}' for k in row)})"), dict(row))
  return str(row["id"])


async def seed_bank(session: AsyncSession, company_id: UUID, user_id: UUID, synced_at: datetime | None) -> tuple[str, str]:
  """The account the invoice asks the customer to pay to, behind a bank connection: (cash account, bank connection)."""
  bank_id, cash_id = uuid4(), await insert_cash_account(session, company_id, "1930", is_primary=True)
  await session.execute(
    text("INSERT INTO bank_connections (id, user_id, company_id, bank_name, status, last_synced_at) VALUES (:b, :u, :c, 'Testbanken', 'active', :at)"),
    {"b": bank_id, "u": user_id, "c": company_id, "at": synced_at},
  )
  await session.execute(text("UPDATE cash_accounts SET name = 'Företagskonto', bank_connection_id = :b WHERE id = :a"), {"b": bank_id, "a": cash_id})
  await session.execute(
    text("INSERT INTO invoice_payee_defaults (company_id, currency, cash_account_id) VALUES (:c, 'SEK', :a) ON CONFLICT DO NOTHING"),
    {"c": company_id, "a": cash_id},
  )
  return str(cash_id), str(bank_id)


async def insert_delivered(session: AsyncSession, company_id: UUID, user_id: UUID, invoice_id: str) -> None:
  document_id = await insert_document(session, company_id, user_id)
  await session.execute(
    text("""
      INSERT INTO invoice_deliveries (company_id, user_id, invoice_id, channel, status, provider_status, provider_status_at, to_addresses, subject,
                                      body_text, body_html, document_attachment_id, attachment_filename, attachment_content_type,
                                      attachment_sha256, sent_at, retention_expires_at)
      VALUES (:c, :u, CAST(:i AS uuid), 'email', 'sent', 'delivered', '2026-08-01T09:01:00Z', ARRAY['ekonomi@kundbolaget.test'], 'Faktura', 'Hej', '<p>Hej</p>',
              :d, 'Faktura.pdf', 'application/pdf', :sha, '2026-08-01T09:00:00Z', '2033-12-31')
    """),
    {"c": company_id, "u": user_id, "i": invoice_id, "d": document_id, "sha": "a" * 64},
  )


async def create_case_world(session: AsyncSession, company: UUID, user: UUID, *, now: datetime = OPENED_AT, **invoice: Any) -> CaseWorld:
  world = CaseWorld(session, company, user, now=now)
  world.cash_account, world.bank = await seed_bank(session, company, user, now - timedelta(hours=1))
  world.customer = str(
    await insert_customer(
      session,
      company,
      user,
      CUSTOMER_NAME,
      customer_type="swedish_business",
      country="SE",
      address_line1="Norrgatan 5",
      postal_code="903 25",
      city="Umeå",
      org_number="556012-5790",
      customer_number="K-17",
      email="ekonomi@kundbolaget.test",
    )
  )
  values: dict[str, Any] = {
    "invoice_date": date(2026, 8, 1),
    "due_date": date(2026, 8, 31),
    "subtotal": Decimal(1000),
    "vat_amount": Decimal(250),
    "total": Decimal(1250),
    "remaining_amount": Decimal(1250),
    **invoice,
  }
  world.invoice = str(await insert_invoice(session, company, user, status="sent", invoice_number=INVOICE_NUMBER, customer_id=UUID(world.customer), **values))
  await insert_delivered(session, company, user, world.invoice)
  await insert_connection(session, company, user)
  return world


# ── The daily batch's owner (agent.api.24), with its TS behavior ─────────────────────────────────────────────────


async def expire_stale_daily_batches(session: AsyncSession, operation_type: str, company_id: Any | None, now: datetime) -> int:
  rows = await session.execute(
    text("""
      UPDATE pending_operations SET status = 'rejected', resolved_at = :now, rejection_category = 'expired', result_data = CAST(:result AS jsonb)
      WHERE operation_type = :t AND status = 'pending' AND created_at < :cutoff AND (CAST(:c AS uuid) IS NULL OR company_id = CAST(:c AS uuid))
      RETURNING id
    """),
    {
      "now": now,
      "result": json.dumps({"auto_rejected": True, "reason": "expired"}),
      "t": operation_type,
      "cutoff": now - timedelta(hours=71),
      "c": str(company_id) if company_id else None,
    },
  )
  return len(rows.all())


async def resolve_daily_batch_owner(session: AsyncSession, company_id: Any, preferred_user_id: str | None) -> str | None:
  members = (await session.execute(text("SELECT user_id, role FROM company_members WHERE company_id = :c"), {"c": company_id})).all()
  if any(str(m.user_id) == preferred_user_id for m in members):
    return preferred_user_id
  return next((str(m.user_id) for m in members if m.role == "owner"), None)


def get_risk_level(operation_type: str) -> str:
  assert operation_type == "collections_daily_batch"
  return "high"


def install_batch_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, daily_batch_staging, "expire_stale_daily_batches", expire_stale_daily_batches)
  fake_if_stubbed(monkeypatch, daily_batch_staging, "resolve_daily_batch_owner", resolve_daily_batch_owner)
  fake_if_stubbed(monkeypatch, agent_service, "get_risk_level", get_risk_level)
