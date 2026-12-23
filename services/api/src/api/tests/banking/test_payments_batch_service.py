"""Port of src/lib/payments/__tests__/batch-service.test.ts (56 its, 59 cases): previewSupplierPaymentBatch,
createSupplierPaymentBatch and renderSupplierPaymentBatchFile (api.transactions.payments.batch_service).

The TS queued Supabase results; here the company, its settings, the supplier and its invoices are real rows, and an
active batch is a real supplier_payment_batches row with its item. The write RPC create_supplier_payment_batch is
purchasing's (a stub until it lands); the TS mocked it, and so does this file (`Rpc`): a queued answer, or a real
Postgres error raised from inside the call (a DO block with the SQLSTATE, message, DETAIL and HINT the TS queued).
PostgREST's PGRST202 (a function missing from the schema cache) has no Fortknox equivalent; its case raises the
missing-function error Postgres itself gives (42883). A queued `{ error }` on the active-batch read is the table
being unreadable (renamed inside the test's transaction). The logger is the assertion surface for #2060, captured
with structlog.testing.capture_logs. The luhn, bank-account and attest-policy owner stubs are faked (payments_fakes).

The paying account (crm#1483) is a real cash_accounts row: `world` seeds the company's only bank account, 1930 without an
IBAN, which borrows the settings IBAN and BIC, as makePayingCashAccount did. Not ported: 'reads the settings again
without the agreement id while its column is not there yet' (tolerateMissingNordeaAgreementId, a deploy-window fallback;
Fortknox's schema has the column, and the answer it ends in is the case before it).

AT_PIN marks the cases that need batch-service.ts or pain001-supplier.ts at f55bc8614."""

import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.supplier_invoices import service as supplier_invoices_service
from api.tests.banking.conftest import insert_cash_account
from api.tests.fixtures.payment_orders import InvoiceWorld, SeedStatus, create_order, move_order
from api.tests.port_manifest import behind_pin
from api.transactions.payments import batch_service
from api.transactions.payments.batch_service import create_supplier_payment_batch, preview_supplier_payment_batch, render_supplier_payment_batch_file
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

AT_PIN = behind_pin("files", "src/lib/payments/batch-service.ts", "the payment batch at f55bc8614")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SETTINGS = {
  "company_name": "Testbolaget AB",
  "org_number": "556677-8899",
  "city": "Stockholm",
  "iban": "SE3550000000054910000003",
  "bic": "ESSESESS",
  "bankgiro": "991-2346",
  "clearing_number": None,
  "bank_name": None,
}
SUPPLIER = {
  "name": "Derome Bygg & Industri AB",
  "city": "Veddige",
  "bankgiro": "5050-1055",
  "plusgiro": None,
  "bank_account": None,
  "clearing_number": None,
  "account_number": None,
}


# A Svea Bank company: its file upload takes Bankgirot's LB file and no pain.001 (crm#1424).
SVEA = {"iban": "SE4496600000000012345678", "bic": "SVEASESS"}
# The two ids Swedbank assigns, in the formats its MIG 2.0 states.
SWEDBANK_IDS = {"swedbank_signer_id": "123456789ORI0001", "swedbank_corporate_pay_id": "123456789CPO0001"}


async def set_company(
  session: AsyncSession, company_id: UUID, *, name: str = "Testbolaget AB", org_number: str | None = "556677-8899", **settings: Any
) -> None:
  """companyRow and settingsRow: the companies row's name/org_number and its company_settings."""
  await session.execute(text("UPDATE companies SET name = :n, org_number = :o WHERE id = :c"), {"n": name, "o": org_number, "c": company_id})
  values = {**SETTINGS, **settings}
  cols = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  updates = ", ".join(f"{k} = EXCLUDED.{k}" for k in values)
  await session.execute(
    text(f"INSERT INTO company_settings (company_id, {cols}) VALUES (:company_id, {params}) ON CONFLICT (company_id) DO UPDATE SET {updates}"),
    {"company_id": company_id, **values},
  )


_CASTS = {"approved_at": "timestamptz", "due_date": "date"}


async def insert_invoice(session: AsyncSession, company_id: UUID, user_id: UUID, **overrides: Any) -> str:
  """invoiceRow: an approved SEK invoice due 2099-08-20 with 737.50 left, from a bankgiro supplier in Veddige."""
  supplier = {**SUPPLIER, **overrides.pop("supplier", {})}
  supplier_id = overrides.pop("supplier_id", None) or uuid4()
  columns, params = ", ".join(supplier), ", ".join(f":{k}" for k in supplier)
  await session.execute(
    text(f"INSERT INTO suppliers (id, user_id, company_id, {columns}) VALUES (:id, :u, :c, {params}) ON CONFLICT DO NOTHING"),
    {"id": supplier_id, "u": user_id, "c": company_id, **supplier},
  )
  values: dict[str, Any] = {
    "status": "approved",
    "approved_at": "2026-08-01T10:00:00Z",
    "due_date": "2099-08-20",
    "remaining_amount": Decimal("737.5"),
    "total": Decimal("737.5"),
    "currency": "SEK",
    "is_credit_note": False,
    "payment_reference": None,
    "supplier_invoice_number": "CD3014794407",
    **overrides,
  }
  invoice_id = uuid4()
  await session.execute(
    text(f"""
      INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, invoice_date, subtotal, vat_amount, {", ".join(values)})
      VALUES (:id, :u, :c, :s, floor(random() * 1000000)::int, '2026-08-01', 0, 0,
              {", ".join(f"CAST(CAST(:{k} AS text) AS {_CASTS[k]})" if k in _CASTS else f":{k}" for k in values)})
    """),
    {"id": invoice_id, "u": user_id, "c": company_id, "s": supplier_id, **values},
  )
  return str(invoice_id)


def supplier_paying(**payee: Any) -> dict[str, Any]:
  """The default supplier with its bankgiro swapped for another payee field."""
  return {"bankgiro": None, **payee}


BANK_ACCOUNT = supplier_paying(clearing_number="6000", account_number="123456789")


async def invoices_to_every_payee_type(session: AsyncSession, company_id: UUID, user_id: UUID) -> tuple[str, str, str]:
  """An invoice per payee type: bankgiro (the default), plusgiro, bank account."""
  return (
    await insert_invoice(session, company_id, user_id, supplier_invoice_number="BG"),
    await insert_invoice(session, company_id, user_id, supplier_invoice_number="PG", supplier=supplier_paying(plusgiro="123456-6")),
    await insert_invoice(session, company_id, user_id, supplier_invoice_number="ACCT", supplier=BANK_ACCOUNT),
  )


async def bank_payment_order(session: AsyncSession, company_id: UUID, user_id: UUID, invoice_id: str, status: SeedStatus) -> None:
  """An open bank payment order that covers the invoice."""
  account = (await session.execute(text("SELECT id FROM cash_accounts WHERE company_id = :c AND is_primary"), {"c": company_id})).scalar_one()
  order = await create_order(session, InvoiceWorld(user_id, company_id, UUID(invoice_id), account), "737.5")
  await move_order(session, order.id, status)


async def decide_payee(session: AsyncSession, company_id: UUID, user_id: UUID, supplier_id: UUID, payee_key: str, decision: str) -> None:
  """A person's decision on an account the supplier's invoices state."""
  await session.execute(
    text("""
      INSERT INTO supplier_payee_confirmations (company_id, supplier_id, payee_key, decision, decided_by, decided_at)
      VALUES (:c, :s, :k, :d, :u, '2026-10-14T09:00:00Z')
    """),
    {"c": company_id, "s": supplier_id, "k": payee_key, "d": decision, "u": user_id},
  )


async def set_org_numbers(session: AsyncSession, company_id: UUID, *, company: str | None, settings: str | None) -> None:
  """The two stored copies of the organisation number."""
  await session.execute(text("UPDATE companies SET org_number = :o WHERE id = :c"), {"o": company, "c": company_id})
  await session.execute(text("UPDATE company_settings SET org_number = :o WHERE company_id = :c"), {"o": settings, "c": company_id})


async def insert_active_batch(session: AsyncSession, company_id: UUID, user_id: UUID, invoice_id: str) -> str:
  """activeItems: a created batch holding the invoice."""
  batch_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_payment_batches (id, company_id, user_id, format, total_amount, item_count, msg_id, debtor_snapshot)
      VALUES (:id, :c, :u, 'pain001', 737.5, 1, 'M', '{}'::jsonb)
    """),
    {"id": batch_id, "c": company_id, "u": user_id},
  )
  await session.execute(
    text("""
      INSERT INTO supplier_payment_batch_items (batch_id, company_id, supplier_invoice_id, amount, payment_date, payee_type, payee_bankgiro, payee_name,
                                                reference_type, reference)
      VALUES (:b, :c, :i, 737.5, '2099-08-20', 'bankgiro', '50501055', 'Derome', 'invoice_number', 'CD3014794407')
    """),
    {"b": batch_id, "c": company_id, "i": invoice_id},
  )
  return str(batch_id)


@asynccontextmanager
async def unreadable_batch_items(session: AsyncSession) -> AsyncIterator[None]:
  """The active-batch lookup errors: the items table is gone for the statement (renamed inside the transaction)."""
  await session.execute(text("ALTER TABLE supplier_payment_batch_items RENAME TO supplier_payment_batch_items_hidden"))
  yield


def batch_row(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "b0000000-0000-0000-0000-000000000001",
    "format": "pain001",
    "status": "created",
    "currency": "SEK",
    "total_amount": 737.5,
    "item_count": 1,
    "msg_id": "ACCOUNTED-5566778899-BB0000000",
    "debtor_snapshot": {"name": "Testbolaget AB", "org_number": "556677-8899", "iban": "SE3550000000054910000003", "bic": "ESSESESS"},
    "file_generated_at": None,
    "download_count": 0,
    "cancelled_at": None,
    "cancelled_by": None,
    "created_at": "2026-08-10T12:00:00Z",
    "updated_at": "2026-08-10T12:00:00Z",
    **overrides,
  }


class Rpc:
  """The create_supplier_payment_batch RPC: each call takes the next queued answer, a dict / None payload or an error
  `{code, message, details?, hint?}` raised by Postgres from inside the call."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, *answers: Any) -> None:
    self.calls: list[dict[str, Any]] = []
    self.answers = list(answers)

    async def rpc(
      session: AsyncSession,
      company_id: Any,
      batch_id: str,
      format_: str,
      msg_id: str,
      debtor_snapshot: dict[str, Any],
      items: list[dict[str, Any]],
      confirm_already_batched: bool = False,
      user_id: Any = None,
    ) -> Any:
      self.calls.append(
        {
          "p_company_id": company_id,
          "p_batch_id": batch_id,
          "p_format": format_,
          "p_msg_id": msg_id,
          "p_debtor_snapshot": debtor_snapshot,
          "p_items": items,
          "p_confirm_already_batched": confirm_already_batched,
          "p_user_id": user_id,
        }
      )
      answer = self.answers.pop(0)
      if isinstance(answer, dict) and "error" in answer:
        e = answer["error"]
        options = [f"ERRCODE = '{e['code']}'"]
        if e.get("details"):
          options.append(f"DETAIL = {_sql_literal(e['details'])}")
        if e.get("hint"):
          options.append(f"HINT = {_sql_literal(e['hint'])}")
        await session.execute(text(f"DO $$ BEGIN RAISE EXCEPTION USING MESSAGE = {_sql_literal(e['message'])}, {', '.join(options)}; END $$"))
      return answer

    monkeypatch.setattr(supplier_invoices_service, "create_supplier_payment_batch", rpc)


def _sql_literal(value: str) -> str:
  return "'" + value.replace("'", "''") + "'"


def errors(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [entry for entry in logs if entry["log_level"] == "error"]


def context(entry: dict[str, Any]) -> dict[str, Any]:
  return {k: v for k, v in entry.items() if k not in ("event", "log_level")}


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> tuple[UUID, UUID]:
  await set_company(session, company)
  await insert_cash_account(session, company, name="Företagskonto (SEK)", is_primary=True)
  return company, user.id


async def paying_account(session: AsyncSession, company_id: UUID, ledger_account: str = "1930", **columns: Any) -> str:
  """The company's account on that ledger, with these columns set; its id."""
  params = {"c": company_id, "l": ledger_account, **columns}
  sets = ", ".join(f"{k} = :{k}" for k in columns) or "name = name"
  updated = await session.execute(text(f"UPDATE cash_accounts SET {sets} WHERE company_id = :c AND ledger_account = :l RETURNING id::text"), params)
  return updated.scalar_one()


@pytest.mark.asyncio
class TestPreviewSupplierPaymentBatch:
  async def test_returns_eligible_lines_with_payee_reference_and_totals(self, session: AsyncSession, world: tuple[UUID, UUID]) -> None:
    company_id, user_id = world
    inv = await insert_invoice(session, company_id, user_id)
    preview = await preview_supplier_payment_batch(session, company_id, {"ids": [inv]})
    assert preview["excluded"] == []
    assert len(preview["eligible"]) == 1
    line = preview["eligible"][0]
    assert line["id"] == inv
    assert line["supplier_name"] == "Derome Bygg & Industri AB"
    assert line["amount"] == Decimal("737.5")
    assert line["payment_date"] == "2099-08-20"
    assert line["payee"] == {"type": "bankgiro", "label": "BG 5050-1055"}
    assert line["reference"] == {"type": "invoice_number", "value": "CD3014794407"}
    assert line["warnings"] == []
    assert preview["total"] == Decimal("737.5")
    assert preview["debtor_ok"] is True

  @AT_PIN
  async def test_excludes_an_invoice_a_bank_payment_order_still_covers_by_name(self, session: AsyncSession, world: tuple[UUID, UUID]) -> None:
    inv = await insert_invoice(session, *world)
    await bank_payment_order(session, *world, inv, "awaiting_signature")
    preview = await preview_supplier_payment_batch(session, world[0], {"ids": [inv]})
    assert preview["eligible"] == []
    assert preview["excluded"] == [{"id": inv, "reason": "in_bank_payment"}]

  @AT_PIN
  async def test_leaves_out_an_invoice_that_states_bank_details_nobody_approved_for_the_supplier_as_payee_unconfirmed(
    self, session: AsyncSession, world: tuple[UUID, UUID]
  ) -> None:
    company_id, user_id = world
    supplier_id = uuid4()
    ids = [
      await insert_invoice(session, company_id, user_id, supplier_id=supplier_id, supplier_invoice_number=f"F-{n}", payee_bankgiro=stated)
      for n, stated in enumerate(("9020-0007", "5402-0102", "5050-1055"))
    ]
    await decide_payee(session, company_id, user_id, supplier_id, "bankgiro:54020102", "confirmed")
    preview = await preview_supplier_payment_batch(session, company_id, {"ids": ids})
    assert preview["excluded"] == [{"id": ids[0], "reason": "payee_unconfirmed"}]
    # A confirmed account pays as today: the file pays the card's account.
    assert [(line["id"], line["payee"]["label"]) for line in preview["eligible"]] == [(ids[1], "BG 5050-1055"), (ids[2], "BG 5050-1055")]

  async def test_excludes_ineligible_invoices_with_a_reason_and_unknown_ids_as_not_found(self, session: AsyncSession, world: tuple[UUID, UUID]) -> None:
    company_id, user_id = world
    inv = await insert_invoice(session, company_id, user_id, status="paid")
    ghost = str(uuid4())
    preview = await preview_supplier_payment_batch(session, company_id, {"ids": [inv, ghost]})
    assert preview["eligible"] == []
    assert preview["excluded"] == [{"id": inv, "reason": "not_payable"}, {"id": ghost, "reason": "not_found"}]

  async def test_fails_closed_when_the_active_batch_lookup_errors(self, session: AsyncSession, world: tuple[UUID, UUID]) -> None:
    company_id, user_id = world
    inv = await insert_invoice(session, company_id, user_id)
    async with unreadable_batch_items(session):
      with pytest.raises(Exception, match="supplier_payment_batch_items"):
        await preview_supplier_payment_batch(session, company_id, {"ids": [inv]})

  async def test_reports_a_missing_debtor_iban_without_blocking_the_preview(self, session: AsyncSession, world: tuple[UUID, UUID]) -> None:
    company_id, user_id = world
    await set_company(session, company_id, iban=None)
    inv = await insert_invoice(session, company_id, user_id)
    preview = await preview_supplier_payment_batch(session, company_id, {"ids": [inv]})
    assert preview["debtor_ok"] is False
    assert preview["debtor_missing"] == "iban"
    assert len(preview["eligible"]) == 1

  @AT_PIN
  async def test_asks_a_swedbank_company_for_the_ids_swedbank_assigns_without_blocking_the_preview(
    self, session: AsyncSession, world: tuple[UUID, UUID]
  ) -> None:
    await set_company(session, world[0], bic="SWEDSESS")
    ids = await invoices_to_every_payee_type(session, *world)
    preview = await preview_supplier_payment_batch(session, world[0], {"ids": list(ids)})
    assert preview["debtor_ok"] is False
    assert preview["debtor_missing"] == "swedbank_ids"
    # The ids lead to an ISO 2.0 file only, so the giro payees are left out already.
    assert [line["id"] for line in preview["eligible"]] == [ids[2]]

  @AT_PIN
  async def test_leaves_bankgiro_and_plusgiro_payees_out_of_a_swedbank_iso_2_0_file_and_keeps_the_bank_account_payee(
    self, session: AsyncSession, world: tuple[UUID, UUID]
  ) -> None:
    """crm#1156: Swedbank's ISO 2.0 service pays to bank accounts only."""
    await set_company(session, world[0], bic="SWEDSESS", **SWEDBANK_IDS)
    bg, pg, acct = await invoices_to_every_payee_type(session, *world)
    preview = await preview_supplier_payment_batch(session, world[0], {"ids": [bg, pg, acct]})
    assert preview["debtor_ok"] is True
    assert [(line["id"], line["payee"]["type"]) for line in preview["eligible"]] == [(acct, "bank_account")]
    assert preview["excluded"] == [{"id": bg, "reason": "swedbank_iso2_giro_payee"}, {"id": pg, "reason": "swedbank_iso2_giro_payee"}]
    assert preview["total"] == Decimal("737.5")

  @AT_PIN
  async def test_keeps_every_payee_type_at_any_other_bank_swedbank_ids_still_saved_or_not(self, session: AsyncSession, world: tuple[UUID, UUID]) -> None:
    await set_company(session, world[0], **SWEDBANK_IDS)  # ESSESESS
    ids = await invoices_to_every_payee_type(session, *world)
    preview = await preview_supplier_payment_batch(session, world[0], {"ids": list(ids)})
    assert preview["debtor_ok"] is True
    assert preview["format"] == "pain001"
    assert [line["payee"]["type"] for line in preview["eligible"]] == ["bankgiro", "plusgiro", "bank_account"]
    assert preview["excluded"] == []

  @AT_PIN
  async def test_makes_a_svea_bank_company_an_lb_file_paying_bankgiro_and_plusgiro_payees_and_leaving_the_bank_account_payee_out(
    self, session: AsyncSession, world: tuple[UUID, UUID]
  ) -> None:
    """crm#1424: Svea Bank answers a pain.001 upload "Content is neither BgLon or LbFile"."""
    await set_company(session, world[0], **SVEA)
    bg, pg, acct = await invoices_to_every_payee_type(session, *world)
    preview = await preview_supplier_payment_batch(session, world[0], {"ids": [bg, pg, acct]})
    assert preview["format"] == "bg_lb"
    assert preview["debtor_ok"] is True
    assert [(line["id"], line["payee"]["type"]) for line in preview["eligible"]] == [(bg, "bankgiro"), (pg, "plusgiro")]
    assert preview["excluded"] == [{"id": acct, "reason": "lb_bank_account_payee"}]

  @AT_PIN
  @pytest.mark.parametrize("bic", ["SVEASES1", "sveases1xxx", "SVEASESSXXX"])
  async def test_knows_svea_bank_by_its_swift_bic_and_open_payments_alike(self, session: AsyncSession, world: tuple[UUID, UUID], bic: str) -> None:
    await set_company(session, world[0], **{**SVEA, "bic": bic})
    inv = await insert_invoice(session, *world)
    assert (await preview_supplier_payment_batch(session, world[0], {"ids": [inv]}))["format"] == "bg_lb"

  @AT_PIN
  async def test_asks_a_svea_bank_company_without_a_bankgiro_for_one_since_its_lb_file_is_sent_from_it(
    self, session: AsyncSession, world: tuple[UUID, UUID]
  ) -> None:
    await set_company(session, world[0], **SVEA, bankgiro=None)
    inv = await insert_invoice(session, *world)
    preview = await preview_supplier_payment_batch(session, world[0], {"ids": [inv]})
    assert preview["format"] == "bg_lb"
    assert preview["debtor_ok"] is False
    assert preview["debtor_missing"] == "bankgiro"
    assert [line["id"] for line in preview["eligible"]] == [inv]


async def create(session: AsyncSession, world: tuple[UUID, UUID], items: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
  company_id, user_id = world
  return await create_supplier_payment_batch(session, company_id, user_id, {"items": items, **extra})


async def batch_writes(session: AsyncSession, company_id: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM supplier_payment_batches WHERE company_id = :c"), {"c": company_id})).scalar_one()


@pytest.mark.asyncio
class TestCreateSupplierPaymentBatch:
  @AT_PIN
  async def test_refuses_an_invoice_a_bank_payment_order_still_covers_before_calling_the_rpc(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    inv = await insert_invoice(session, *world)
    await bank_payment_order(session, *world, inv, "executed")
    rpc = Rpc(monkeypatch, {"ok": True, "batch": batch_row()})
    result = await create(session, world, [{"supplier_invoice_id": inv}])
    assert result == {"ok": False, "code": "ineligible", "details": [{"id": inv, "reason": "in_bank_payment"}]}
    assert rpc.calls == []

  @AT_PIN
  async def test_creates_a_batch_through_the_atomic_rpc_with_snapshotted_payee_rows_and_a_derived_msg_id(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id, user_id = world
    inv = await insert_invoice(session, company_id, user_id)
    rpc = Rpc(monkeypatch, {"ok": True, "batch": batch_row()})
    result = await create(session, world, [{"supplier_invoice_id": inv}])
    assert result == {"ok": True, "batch": batch_row()}

    # No direct table writes: the RPC is the only write path.
    assert await batch_writes(session, company_id) == 0

    assert len(rpc.calls) == 1
    args = rpc.calls[0]
    assert args["p_company_id"] == company_id
    assert args["p_user_id"] == user_id
    assert args["p_format"] == "pain001"
    assert args["p_confirm_already_batched"] is False
    assert args["p_debtor_snapshot"] == {
      "name": "Testbolaget AB",
      "org_number": "5566778899",
      "iban": "SE3550000000054910000003",
      "bic": "ESSESESS",
      "bankgiro": "9912346",
      "city": "Stockholm",
    }
    assert UUID_RE.search(args["p_batch_id"])
    # The MsgId carries the product name (getBranding().appName): FORTKNOX- here, ACCOUNTED- in Accounted.
    assert args["p_msg_id"].startswith("FORTKNOX-5566778899-B")
    assert len(args["p_msg_id"]) <= 35

    items = args["p_items"]
    assert len(items) == 1
    assert items[0] == {
      "supplier_invoice_id": inv,
      "amount": 737.5,
      "payment_date": "2099-08-20",
      "payee_type": "bankgiro",
      "payee_bankgiro": "50501055",
      "payee_plusgiro": None,
      "payee_clearing": None,
      "payee_account": None,
      "payee_name": "Derome Bygg & Industri AB",
      "payee_city": "Veddige",
      "reference_type": "invoice_number",
      "reference": "CD3014794407",
    }
    # batch_id and company_id come from p_batch_id / p_company_id in SQL.
    assert "batch_id" not in items[0]
    assert "company_id" not in items[0]
    # Money crosses into purchasing's RPC port as Decimal, never float.
    assert isinstance(items[0]["amount"], Decimal)

  async def test_maps_an_in_transaction_already_batched_refusal_from_the_rpc_onto_the_same_result(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The app-side pre-check saw no active batch, but a concurrent create committed one before the RPC took its lock:
    # the RPC's recheck refuses and the service must surface it exactly like the pre-check does.
    inv = await insert_invoice(session, *world)
    Rpc(monkeypatch, {"ok": False, "code": "already_batched", "details": [{"id": inv, "batch_id": "batch-9"}]})
    result = await create(session, world, [{"supplier_invoice_id": inv}])
    assert result == {"ok": False, "code": "already_batched", "details": [{"id": inv, "batch_id": "batch-9"}]}

  async def test_maps_in_transaction_ineligible_and_amount_refusals_from_the_rpc(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    inv = await insert_invoice(session, *world)
    Rpc(
      monkeypatch,
      {"ok": False, "code": "ineligible", "details": [{"id": inv, "reason": "not_payable"}]},
      {"ok": False, "code": "amount_exceeds_remaining", "details": [{"id": inv}]},
    )
    items = [{"supplier_invoice_id": inv}]
    assert await create(session, world, items) == {"ok": False, "code": "ineligible", "details": [{"id": inv, "reason": "not_payable"}]}
    assert await create(session, world, items) == {"ok": False, "code": "amount_exceeds_remaining", "details": [{"id": inv}]}

  async def test_maps_an_rpc_error_to_create_failed_and_logs_the_raw_error(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id, user_id = world
    inv = await insert_invoice(session, company_id, user_id)
    message = 'new row for relation "supplier_payment_batch_items" violates check constraint "supplier_payment_batch_items_payee_fields_match"'
    rpc = Rpc(monkeypatch, {"error": {"code": "23514", "message": message, "details": "Failing row contains (...)."}})
    with capture_logs() as logs:
      result = await create(session, world, [{"supplier_invoice_id": inv}])

    # The client contract is unchanged: a generic create_failed, nothing else.
    assert result == {"ok": False, "code": "create_failed"}
    # The diagnosis lives in the log (#2060): SQLSTATE and message only, keyed by company, batch and item count.
    # Exact match on purpose: details and hint, the debtor snapshot and the item rows must never ride along.
    logged = errors(logs)
    assert len(logged) == 1
    assert logged[0]["event"] == "create_supplier_payment_batch RPC failed"
    ctx = context(logged[0])
    assert ctx == {"companyId": str(company_id), "batchId": ctx["batchId"], "itemCount": 1, "rpcError": {"code": "23514", "message": message}}
    assert UUID_RE.search(ctx["batchId"])
    assert ctx["batchId"] == rpc.calls[0]["p_batch_id"]

  async def test_never_logs_details_or_hint(self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch) -> None:
    inv = await insert_invoice(session, *world)
    iban = "SE4550000000058398257466"
    message = 'new row for relation "supplier_payment_batch_items" violates check constraint "supplier_payment_batch_items_payee_fields_match"'
    hint = f"Check the payee fields for Anna Andersson ({iban})."
    Rpc(
      monkeypatch,
      {
        "error": {
          "code": "23514",
          "message": message,
          # Where Postgres quotes the entire failing row (payee name, account).
          "details": "Failing row contains (b0000000-0000-0000-0000-000000000001, c0000000-0000-0000-0000-000000000001, "
          + f"737.50, 2099-08-15, bank_account, null, null, 5000, {iban}, Anna Andersson, invoice_number, CD3014794407).",
          "hint": hint,
        }
      },
    )
    with capture_logs() as logs:
      result = await create(session, world, [{"supplier_invoice_id": inv}])
    assert result == {"ok": False, "code": "create_failed"}

    logged = errors(logs)
    assert len(logged) == 1
    ctx = context(logged[0])
    # Nothing from details or hint, in any shape, anywhere in the context.
    serialized = json.dumps(ctx, default=str)
    assert iban not in serialized
    assert "Anna Andersson" not in serialized
    assert "Failing row" not in serialized
    assert hint not in serialized
    assert "details" not in ctx["rpcError"]
    assert "hint" not in ctx["rpcError"]
    # Only the two fields with diagnostic value, verbatim.
    assert ctx["rpcError"] == {"code": "23514", "message": message}

  async def test_logs_a_missing_function_the_same_way_still_as_create_failed(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """PGRST202 in the TS (a schema-cache miss right after a deploy); Postgres's own undefined_function here."""
    company_id, user_id = world
    inv = await insert_invoice(session, company_id, user_id)
    message = "function public.create_supplier_payment_batch(uuid, uuid) does not exist"
    Rpc(monkeypatch, {"error": {"code": "42883", "message": message, "details": "Searched for the function ...", "hint": "Perhaps you meant ..."}})
    with capture_logs() as logs:
      result = await create(session, world, [{"supplier_invoice_id": inv}])
    assert result == {"ok": False, "code": "create_failed"}
    logged = errors(logs)
    assert logged[0]["event"] == "create_supplier_payment_batch RPC failed"
    ctx = context(logged[0])
    assert ctx["companyId"] == str(company_id)
    assert ctx["itemCount"] == 1
    assert ctx["rpcError"] == {"code": "42883", "message": message}

  async def test_maps_an_unknown_rpc_refusal_code_and_an_empty_rpc_payload_to_create_failed(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id, user_id = world
    inv = await insert_invoice(session, company_id, user_id)
    Rpc(monkeypatch, {"ok": False, "code": "something_new"}, None)
    items = [{"supplier_invoice_id": inv}]
    with capture_logs() as logs:
      unknown = await create(session, world, items)
      assert unknown == {"ok": False, "code": "create_failed"}
      # An unmapped refusal code is logged with the code itself, so a code added in SQL without a client mapping
      # cannot vanish behind create_failed.
      logged = errors(logs)
      assert len(logged) == 1
      assert logged[-1]["event"] == "create_supplier_payment_batch RPC refused with an unmapped code"
      ctx = context(logged[-1])
      assert ctx == {"companyId": str(company_id), "batchId": ctx["batchId"], "itemCount": 1, "rpcCode": "something_new", "rpcDetails": None}
      assert UUID_RE.search(ctx["batchId"])

      empty = await create(session, world, items)
      assert empty == {"ok": False, "code": "create_failed"}
      logged = errors(logs)
      assert len(logged) == 2
      assert logged[-1]["event"] == "create_supplier_payment_batch RPC returned no payload"
      ctx = context(logged[-1])
      assert ctx == {"companyId": str(company_id), "batchId": ctx["batchId"], "itemCount": 1}
      assert UUID_RE.search(ctx["batchId"])

  async def test_does_not_log_when_the_rpc_succeeds_or_refuses_with_a_mapped_code(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    inv = await insert_invoice(session, *world)
    Rpc(monkeypatch, {"ok": True, "batch": batch_row()}, {"ok": False, "code": "already_batched", "details": [{"id": inv, "batch_id": "b"}]})
    items = [{"supplier_invoice_id": inv}]
    with capture_logs() as logs:
      created = await create(session, world, items)
      assert created["ok"] is True
      refused = await create(session, world, items)
      assert refused["ok"] is False
      assert refused["code"] == "already_batched"
    assert errors(logs) == []

  async def test_rejects_the_whole_batch_when_any_invoice_is_ineligible(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    inv1 = await insert_invoice(session, *world)
    inv2 = await insert_invoice(session, *world, currency="EUR")
    rpc = Rpc(monkeypatch)
    result = await create(session, world, [{"supplier_invoice_id": inv1}, {"supplier_invoice_id": inv2}])
    assert result == {"ok": False, "code": "ineligible", "details": [{"id": inv2, "reason": "foreign_currency"}]}
    assert rpc.calls == []

  @AT_PIN
  async def test_refuses_a_create_naming_an_invoice_whose_stated_bank_details_a_person_rejected(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id, user_id = world
    supplier_id = uuid4()
    inv = await insert_invoice(session, company_id, user_id, supplier_id=supplier_id, payee_bankgiro="9020-0007")
    await decide_payee(session, company_id, user_id, supplier_id, "bankgiro:90200007", "rejected")
    rpc = Rpc(monkeypatch, {"ok": True, "batch": batch_row()})
    result = await create(session, world, [{"supplier_invoice_id": inv}])
    assert result == {"ok": False, "code": "ineligible", "details": [{"id": inv, "reason": "payee_rejected"}]}
    assert rpc.calls == []

  async def test_rejects_an_amount_override_above_the_remaining_amount(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    inv = await insert_invoice(session, *world)
    rpc = Rpc(monkeypatch)
    result = await create(session, world, [{"supplier_invoice_id": inv, "amount": 800}])
    assert result == {"ok": False, "code": "amount_exceeds_remaining", "details": [{"id": inv}]}
    assert rpc.calls == []

  async def test_refuses_an_invoice_already_in_an_active_batch_unless_confirmed(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id, user_id = world
    inv = await insert_invoice(session, company_id, user_id)
    batch_id = await insert_active_batch(session, company_id, user_id, inv)
    rpc = Rpc(monkeypatch)
    result = await create(session, world, [{"supplier_invoice_id": inv}])
    assert result == {"ok": False, "code": "already_batched", "details": [{"id": inv, "batch_id": batch_id}]}
    assert rpc.calls == []

  async def test_proceeds_past_an_active_batch_when_explicitly_confirmed_and_forwards_the_confirmation_to_the_rpc(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id, user_id = world
    inv = await insert_invoice(session, company_id, user_id)
    await insert_active_batch(session, company_id, user_id, inv)
    rpc = Rpc(monkeypatch, {"ok": True, "batch": batch_row()})
    result = await create(session, world, [{"supplier_invoice_id": inv}], confirm_already_batched=True)
    assert result["ok"] is True
    assert rpc.calls[0]["p_confirm_already_batched"] is True

  async def test_fails_closed_when_the_active_batch_lookup_errors_instead_of_skipping_the_guard(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    inv = await insert_invoice(session, *world)
    rpc = Rpc(monkeypatch)
    async with unreadable_batch_items(session):
      with pytest.raises(Exception, match="supplier_payment_batch_items"):
        await create(session, world, [{"supplier_invoice_id": inv}])
    assert rpc.calls == []

  @AT_PIN
  async def test_fails_up_front_when_the_debtor_is_incomplete(self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch) -> None:
    await set_company(session, world[0], iban=None)
    rpc = Rpc(monkeypatch)
    result = await create(session, world, [{"supplier_invoice_id": str(uuid4())}])
    account = {
      "cash_account_id": await paying_account(session, world[0]),
      "name": "Företagskonto (SEK)",
      "ledger_account": "1930",
      "iban_last4": None,
    }
    assert result == {"ok": False, "code": "debtor_incomplete", "missing": "iban", "account": account}
    assert rpc.calls == []

  async def test_drops_an_invalid_company_bankgiro_from_the_snapshot_instead_of_debiting_it(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_company(session, world[0], bankgiro="1234-5678")
    inv = await insert_invoice(session, *world)
    rpc = Rpc(monkeypatch, {"ok": True, "batch": batch_row()})
    result = await create(session, world, [{"supplier_invoice_id": inv}])
    assert result["ok"] is True
    assert rpc.calls[0]["p_debtor_snapshot"]["bankgiro"] is None

  @AT_PIN
  @pytest.mark.parametrize(
    ("company_copy", "settings_copy"),
    [
      pytest.param("", "165566778899", id="snapshots the 10-digit number from either stored copy, so the file names one sender"),
      pytest.param("556677-8899", "", id="takes the company copy when the settings copy is an empty string"),
    ],
  )
  async def test_the_org_number_snapshot(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch, company_copy: str, settings_copy: str
  ) -> None:
    await set_org_numbers(session, world[0], company=company_copy, settings=settings_copy)
    assert (await self._snapshot(session, world, monkeypatch))["org_number"] == "5566778899"

  async def _snapshot(self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch, **invoice: Any) -> dict[str, Any]:
    """The debtor snapshot of a batch created for one invoice."""
    inv = await insert_invoice(session, *world, **invoice)
    rpc = Rpc(monkeypatch, {"ok": True, "batch": batch_row()})
    result = await create(session, world, [{"supplier_invoice_id": inv}])
    assert result["ok"] is True, result
    return rpc.calls[0]["p_debtor_snapshot"]

  async def _refusal(self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A create that must stop before the RPC."""
    inv = await insert_invoice(session, *world)
    rpc = Rpc(monkeypatch, {"ok": True, "batch": batch_row()})
    result = await create(session, world, [{"supplier_invoice_id": inv}])
    assert rpc.calls == []
    return result

  async def test_requires_an_organisation_number_for_the_initgpty_orgid(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_company(session, world[0], org_number=None)
    await session.execute(text("UPDATE company_settings SET org_number = NULL WHERE company_id = :c"), {"c": world[0]})
    rpc = Rpc(monkeypatch)
    result = await create(session, world, [{"supplier_invoice_id": str(uuid4())}])
    assert result == {"ok": False, "code": "debtor_incomplete", "missing": "org_number"}
    assert rpc.calls == []

  @AT_PIN
  async def test_refuses_when_no_bic_is_saved_and_none_can_be_derived_the_debtor_bank_must_be_known(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # A foreign IBAN names no Swedish bank code, and no BIC is saved.
    await set_company(session, world[0], iban="DK5000400440116243", bic=None, bank_name="Testbanken")
    account = {
      "cash_account_id": await paying_account(session, world[0]),
      "name": "Företagskonto (SEK)",
      "ledger_account": "1930",
      "iban_last4": "6243",
    }
    assert await self._refusal(session, world, monkeypatch) == {"ok": False, "code": "debtor_incomplete", "missing": "bic", "account": account}

  @AT_PIN
  async def test_derives_the_danske_bank_bic_from_the_clearing_number_when_none_is_saved_and_the_file_then_debits_the_iban(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # No BIC in settings; 1234 is in Danske Bank's clearing series.
    await set_company(session, world[0], iban="SE72 1200 0000 0122 0011 1878", bic=None, clearing_number="1234")
    snapshot = await self._snapshot(session, world, monkeypatch)
    # The company bankgiro still rides along in the snapshot: the bank rule lives in the generator.
    assert (snapshot["iban"], snapshot["bic"], snapshot["bankgiro"]) == ("SE7212000000012200111878", "DABASESX", "9912346")

    content = rendered(snapshot, stored_item())
    debtor_account = element(content, "DbtrAcct")
    assert "<IBAN>SE7212000000012200111878</IBAN>" in debtor_account
    assert "BGNR" not in debtor_account
    assert "<BIC>DABASESX</BIC>" in content

  @AT_PIN
  async def test_refuses_a_swedbank_debtor_without_both_ids_swedbank_assigns_since_swedbank_refuses_that_file(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    signer, agreement = SWEDBANK_IDS["swedbank_signer_id"], SWEDBANK_IDS["swedbank_corporate_pay_id"]
    for signer_id, corporate_pay_id in ((None, None), (signer, None), (None, agreement), ("  ", agreement)):
      await set_company(session, world[0], bic="swedsessxxx", swedbank_signer_id=signer_id, swedbank_corporate_pay_id=corporate_pay_id)
      assert await self._refusal(session, world, monkeypatch) == {"ok": False, "code": "debtor_incomplete", "missing": "swedbank_ids"}

  @AT_PIN
  async def test_treats_a_company_whose_paying_account_is_at_a_savings_bank_as_swedbank_when_no_bic_is_saved(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The account's own IBAN names a savings bank (bank code 800); the settings, what invoices print, name SEB. The
    # paying account decides.
    await paying_account(session, world[0], payee_iban="SE6480000832790000012345")
    assert await self._refusal(session, world, monkeypatch) == {"ok": False, "code": "debtor_incomplete", "missing": "swedbank_ids"}

  @AT_PIN
  async def test_snapshots_the_swedbank_ids_and_the_file_names_the_sender_and_the_agreement_by_them(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_company(session, world[0], bic="SWEDSESS", **SWEDBANK_IDS)
    snapshot = await self._snapshot(session, world, monkeypatch, supplier=BANK_ACCOUNT)
    assert {"bic": "SWEDSESS", **SWEDBANK_IDS}.items() <= snapshot.items()

    flat = re.sub(r"\s+", "", rendered(snapshot, stored_item(**BANK_ACCOUNT_ITEM)))
    initiator = element(flat, "InitgPty")
    assert "<Othr><Id>123456789ORI0001</Id><SchmeNm><Cd>BANK</Cd></SchmeNm></Othr>" in initiator
    assert "5566778899" not in initiator
    debtor = element(flat, "Dbtr")
    assert "<Othr><Id>123456789CPO0001</Id><SchmeNm><Cd>BANK</Cd></SchmeNm></Othr>" in debtor
    assert "5566778899" not in debtor

  @AT_PIN
  @pytest.mark.parametrize(
    "picked",
    [
      pytest.param(("bg",), id="a bankgiro payee alone"),
      pytest.param(("acct", "bg", "pg"), id="a batch mixing it with a bank-account payee"),
    ],
  )
  async def test_refuses_a_giro_payee_in_a_swedbank_iso_2_0_file_before_calling_the_rpc(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch, picked: tuple[str, ...]
  ) -> None:
    """crm#1156"""
    await set_company(session, world[0], bic="SWEDSESS", **SWEDBANK_IDS)
    ids = dict(zip(("bg", "pg", "acct"), await invoices_to_every_payee_type(session, *world), strict=True))
    rpc = Rpc(monkeypatch, {"ok": True, "batch": batch_row()})
    result = await create(session, world, [{"supplier_invoice_id": ids[k]} for k in picked])
    assert result == {
      "ok": False,
      "code": "ineligible",
      "details": [{"id": ids[k], "reason": "swedbank_iso2_giro_payee"} for k in picked if k != "acct"],
    }
    assert rpc.calls == []

  @AT_PIN
  async def test_creates_a_svea_bank_companys_batch_as_an_lb_file_through_the_same_rpc(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_company(session, world[0], **SVEA)
    inv = await insert_invoice(session, *world)
    rpc = Rpc(monkeypatch, {"ok": True, "batch": batch_row(format="bg_lb")})
    result = await create(session, world, [{"supplier_invoice_id": inv}])
    assert result["ok"] is True
    assert result["batch"]["format"] == "bg_lb"
    args = rpc.calls[0]
    assert (args["p_format"], args["p_debtor_snapshot"]["bic"], args["p_debtor_snapshot"]["bankgiro"]) == ("bg_lb", "SVEASESS", "9912346")

  @AT_PIN
  async def test_refuses_a_bank_account_payee_in_a_svea_bank_lb_file_and_a_svea_bank_company_without_a_bankgiro_before_the_rpc(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_company(session, world[0], **SVEA)
    bg, _pg, acct = await invoices_to_every_payee_type(session, *world)
    rpc = Rpc(monkeypatch, {"ok": True, "batch": batch_row()})
    mixed = await create(session, world, [{"supplier_invoice_id": bg}, {"supplier_invoice_id": acct}])
    assert mixed == {"ok": False, "code": "ineligible", "details": [{"id": acct, "reason": "lb_bank_account_payee"}]}
    assert rpc.calls == []

    await set_company(session, world[0], **SVEA, bankgiro="")
    assert await self._refusal(session, world, monkeypatch) == {"ok": False, "code": "debtor_incomplete", "missing": "bankgiro"}

  async def test_leaves_the_swedbank_ids_out_of_another_banks_snapshot_even_when_they_are_still_saved(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_company(session, world[0], **SWEDBANK_IDS)  # ESSESESS: the company moved to SEB
    snapshot = await self._snapshot(session, world, monkeypatch)
    assert SWEDBANK_IDS.keys().isdisjoint(snapshot)

  @AT_PIN
  async def test_refuses_a_nordea_debtor_without_its_signer_id_since_nordea_refuses_that_file(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """crm#1530"""
    for ids in ({"nordea_signer_id": None}, {"nordea_signer_id": "  ", "nordea_agreement_id": "NB123456"}, {"nordea_signer_id": None, **SWEDBANK_IDS}):
      await set_company(session, world[0], bic="NDEASESS", **ids)
      assert await self._refusal(session, world, monkeypatch) == {"ok": False, "code": "debtor_incomplete", "missing": "nordea_signer_id"}

  @AT_PIN
  async def test_refuses_a_nordea_debtor_with_the_signer_id_but_no_ccm_agreement_id_nordea_rejects_that_file(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """crm#1530"""
    for agreement in (None, " "):
      await set_company(session, world[0], bic="NDEASESS", nordea_signer_id="NB10000123456", nordea_agreement_id=agreement)
      assert await self._refusal(session, world, monkeypatch) == {"ok": False, "code": "debtor_incomplete", "missing": "nordea_agreement_id"}

  @AT_PIN
  async def test_snapshots_both_nordea_ids_and_the_file_names_the_sender_by_the_signer_id_and_the_debtor_by_the_agreement_id(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    nordea = {"bic": "NDEASESS", "nordea_signer_id": "NB10000123456", "nordea_agreement_id": "NB123456"}
    await set_company(session, world[0], **nordea)
    snapshot = await self._snapshot(session, world, monkeypatch)
    assert nordea.items() <= snapshot.items()
    assert "swedbank_signer_id" not in snapshot

    flat = re.sub(r"\s+", "", rendered(snapshot, stored_item()))
    initiator = element(flat, "InitgPty")
    assert "<Othr><Id>NB10000123456</Id><SchmeNm><Cd>CUST</Cd></SchmeNm></Othr>" in initiator
    assert "5566778899" not in initiator
    debtor = element(flat, "Dbtr")
    assert "<Othr><Id>NB123456</Id><SchmeNm><Cd>BANK</Cd></SchmeNm></Othr>" in debtor
    assert "5566778899" not in debtor

  async def test_leaves_a_saved_nordea_signer_id_out_of_another_banks_snapshot(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # ESSESESS: the company moved to SEB.
    await set_company(session, world[0], nordea_signer_id="NB10000123456", nordea_agreement_id="NB123456")
    snapshot = await self._snapshot(session, world, monkeypatch)
    assert {"nordea_signer_id", "nordea_agreement_id"}.isdisjoint(snapshot)


def stored_item(**overrides: Any) -> dict[str, Any]:
  """One stored batch line paying a bankgiro number by invoice number."""
  return {
    "id": "item-1",
    "batch_id": "b0000000-0000-0000-0000-000000000001",
    "supplier_invoice_id": "inv-1",
    "amount": Decimal("737.5"),
    "payment_date": "2026-08-15",
    "payee_type": "bankgiro",
    "payee_bankgiro": "50501055",
    "payee_plusgiro": None,
    "payee_clearing": None,
    "payee_account": None,
    "payee_name": "Derome Bygg & Industri AB",
    "payee_city": "Veddige",
    "reference_type": "invoice_number",
    "reference": "CD3014794407",
    "created_at": "2026-08-10T12:00:00Z",
    **overrides,
  }


BANK_ACCOUNT_ITEM = {"payee_type": "bank_account", "payee_bankgiro": None, "payee_clearing": "6000", "payee_account": "123456789"}


def debtor_snapshot(**overrides: Any) -> dict[str, Any]:
  """A stored debtor with the company's bankgiro and town."""
  return {
    "name": "Testbolaget AB",
    "org_number": "556677-8899",
    "iban": "SE3550000000054910000003",
    "bic": "ESSESESS",
    "bankgiro": "9912346",
    "city": "Stockholm",
    **overrides,
  }


def rendered(snapshot: dict[str, Any], *items: dict[str, Any]) -> str:
  return render_supplier_payment_batch_file(batch_row(debtor_snapshot=snapshot), list(items))["content"]


def elements(xml: str, tag: str) -> list[str]:
  return re.findall(rf"<{tag}>.*?</{tag}>", xml, re.DOTALL)


def element(xml: str, tag: str) -> str:
  return elements(xml, tag)[0]


# crm#1483: the files paid from the IBAN SEK invoices print. A supplier batch pays from the account the salary verifikat
# credits, the primary, by the same rule as the salary file (src/lib/payments/paying-account.ts).
@pytest.mark.asyncio
class TestTheAccountASupplierBatchPaysFrom:
  IBAN_1930 = "SE4550000000058398257466"
  IBAN_1931 = "SE7150000000058391234567"

  async def _savings(self, session: AsyncSession, world: tuple[UUID, UUID], *, connect_primary: bool) -> None:
    """The savings account 1931 at a connected SEB, and the primary at the same connection when asked."""
    company_id, user_id = world
    connection_id = uuid4()
    await session.execute(
      text("INSERT INTO bank_connections (id, user_id, company_id, bank_name, bic, status) VALUES (:id, :u, :c, 'SEB', 'ESSESESS', 'active')"),
      {"id": connection_id, "u": user_id, "c": company_id},
    )
    connected = {"bank_connection_id": connection_id, "source": "enable_banking"}
    await insert_cash_account(
      session, company_id, ledger_account="1931", name="Sparkonto", external_uid="uid-1931", iban=self.IBAN_1931, payee_iban=self.IBAN_1931, **connected
    )
    await paying_account(session, company_id, name="Företagskonto")
    if connect_primary:
      await paying_account(session, company_id, external_uid="uid-1930", iban=self.IBAN_1930, **connected)

  @AT_PIN
  async def test_snapshots_the_primary_as_debtor_not_the_savings_account_whose_iban_the_settings_mirror(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await self._savings(session, world, connect_primary=True)
    await set_company(session, world[0], iban=self.IBAN_1931)
    inv = await insert_invoice(session, *world)
    rpc = Rpc(monkeypatch, {"ok": True, "batch": batch_row()})
    assert (await create(session, world, [{"supplier_invoice_id": inv}]))["ok"] is True
    snapshot = rpc.calls[0]["p_debtor_snapshot"]
    assert (snapshot["iban"], snapshot["bic"]) == (self.IBAN_1930, "ESSESESS")
    # A bank-account payee is debited from the IBAN (a bankgiro payee at SEB goes BGNR to BGNR).
    content = rendered(snapshot, stored_item(**BANK_ACCOUNT_ITEM))
    assert f"<IBAN>{self.IBAN_1930}</IBAN>" in element(content, "DbtrAcct")
    assert self.IBAN_1931 not in content

  @AT_PIN
  async def test_names_the_account_in_the_preview_when_the_primary_has_no_iban_and_the_company_has_other_accounts(
    self, session: AsyncSession, world: tuple[UUID, UUID]
  ) -> None:
    await self._savings(session, world, connect_primary=False)
    inv = await insert_invoice(session, *world)
    preview = await preview_supplier_payment_batch(session, world[0], {"ids": [inv]})
    assert preview["debtor_ok"] is False
    assert preview["debtor_missing"] == "iban"
    assert preview["debtor_account"] == {
      "cash_account_id": await paying_account(session, world[0]),
      "name": "Företagskonto",
      "ledger_account": "1930",
      "iban_last4": None,
    }
    # Still a preview: the lines show what the file would carry.
    assert len(preview["eligible"]) == 1


class TestRenderSupplierPaymentBatchFile:
  def test_renders_a_deterministic_pain001_file_from_stored_rows_alone(self) -> None:
    batch = batch_row()
    items = [stored_item(payee_city=None)]
    first = render_supplier_payment_batch_file(batch, items)
    second = render_supplier_payment_batch_file(batch, items)
    assert first["content"] == second["content"]
    assert f"<MsgId>{batch['msg_id']}</MsgId>" in first["content"]
    assert "<CreDtTm>2026-08-10T12:00:00Z</CreDtTm>" in first["content"]
    assert first["content_type"] == "application/xml; charset=utf-8"
    assert first["filename"] == "betalfil_20260810_b0000000.xml"

  def test_refuses_a_format_the_renderer_does_not_support(self) -> None:
    with pytest.raises(ValueError, match="Filformatet stöds inte"):
      render_supplier_payment_batch_file(batch_row(format="xml"), [])

  @AT_PIN
  def test_renders_a_stored_lb_batch_from_its_rows_alone(self) -> None:
    """ISO 8859-1 text from the company bankgiro, written on the creation day."""
    batch = batch_row(
      format="bg_lb",
      # 23:30 UTC on 2026-08-10 is already 2026-08-11 in Stockholm: the write date.
      created_at="2026-08-10T23:30:00Z",
      debtor_snapshot=debtor_snapshot(iban="SE4496600000000012345678", bic="SVEASESS", city=None),
    )
    line = {"payee_name": "Åkeri Öst AB", "payee_city": None, "created_at": "2026-08-10T23:30:00Z"}
    items = [
      stored_item(**line, reference_type="ocr", reference="55601234566"),
      stored_item(
        **line,
        id="item-2",
        supplier_invoice_id="inv-2",
        payee_type="plusgiro",
        payee_bankgiro=None,
        payee_plusgiro="1234566",
        reference="F-118",
        amount=Decimal(100),
      ),
    ]
    first = render_supplier_payment_batch_file(batch, items)
    assert first["content"] == render_supplier_payment_batch_file(batch, items)["content"]
    assert first["content_type"] == "text/plain; charset=iso-8859-1"
    assert first["charset"] == "iso-8859-1"
    assert first["filename"] == "betalfil_20260810_b0000000.txt"
    lines = [row for row in first["content"].split("\r\n") if row]
    assert [row[:2] for row in lines] == ["11", "14", "54", "29"]
    assert lines[0][2:18] == "0009912346260811"
    assert lines[1][2:37] == "0050501055" + "55601234566".ljust(25)
    assert lines[2][2:37] == "0001234566" + "F-118".ljust(25)
    assert lines[3][12:32] == "00000002" + "000000083750"
    # The bytes the bank takes: å, ö as one ISO 8859-1 byte each.
    content = batch_service.batch_file_bytes(first)
    assert len(content) == len(first["content"])
    assert 0xC5 in content

  @AT_PIN
  def test_refuses_to_render_an_lb_batch_that_has_no_sender_bankgiro(self) -> None:
    with pytest.raises(ValueError, match="bankgironummer"):
      render_supplier_payment_batch_file(batch_row(format="bg_lb"), [])

  @AT_PIN
  def test_re_renders_a_stored_danske_bank_batch_with_the_iban_debit_msg_id_unchanged(self) -> None:
    # A batch created before the Danske rule: its snapshot carries the company bankgiro, and the file it rendered then
    # debited that bankgiro.
    content = rendered(debtor_snapshot(iban="SE7212000000012200111878", bic="DABASESX"), stored_item())
    debtor_accounts = elements(content, "DbtrAcct")
    assert len(debtor_accounts) == 1
    assert "<IBAN>SE7212000000012200111878</IBAN>" in debtor_accounts[0]
    assert "BGNR" not in debtor_accounts[0]
    assert "9912346" not in content
    assert f"<MsgId>{batch_row()['msg_id']}</MsgId>" in content

  def test_re_renders_a_stored_batch_of_any_other_bank_with_the_bankgiro_debit_it_always_had(self) -> None:
    content = rendered(debtor_snapshot(bic="ESSESESSXXX"), stored_item())
    debtor_account = element(content, "DbtrAcct")
    assert "<Id>9912346</Id>" in debtor_account
    assert "<SchmeNm><Prtry>BGNR</Prtry></SchmeNm>" in debtor_account
    # The BIC is written as stored.
    assert "<BIC>ESSESESSXXX</BIC>" in content

  def test_re_renders_a_swedbank_batch_made_before_the_ids_existed_exactly_as_it_was_first_downloaded(self) -> None:
    content = rendered(debtor_snapshot(bic="SWEDSESS"), stored_item())
    assert "<Othr><Id>5566778899</Id></Othr>" in element(content, "InitgPty")
    assert "<Cd>BANK</Cd>" not in content
    # The MIG 1.0 bankgiro debit it was created with.
    assert "<SchmeNm><Prtry>BGNR</Prtry></SchmeNm>" in element(content, "DbtrAcct")

  @AT_PIN
  def test_re_renders_a_nordea_batch_made_before_the_signer_id_exactly_as_it_was_first_downloaded(self) -> None:
    debtor = debtor_snapshot(iban="SE4530000000031234567890", bic="NDEASESS")
    before = rendered(debtor, stored_item())
    assert "<Othr><Id>5566778899</Id></Othr>" in element(before, "InitgPty")
    assert "<Cd>CUST</Cd>" not in before

    # The same batch with the Signer ID differs in InitgPty alone.
    after = rendered({**debtor, "nordea_signer_id": "NB10000123456"}, stored_item())
    assert after.replace(element(after, "InitgPty"), "") == before.replace(element(before, "InitgPty"), "")
    assert "<Cd>CUST</Cd>" in after
