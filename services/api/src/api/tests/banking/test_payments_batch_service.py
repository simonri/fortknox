"""Port of src/lib/payments/__tests__/batch-service.test.ts (22 cases): previewSupplierPaymentBatch,
createSupplierPaymentBatch and renderSupplierPaymentBatchFile (api.transactions.payments.batch_service).

The TS queued Supabase results; here the company, its settings, the supplier and its invoices are real rows, and an
active batch is a real supplier_payment_batches row with its item. The write RPC create_supplier_payment_batch is
purchasing's (a stub until it lands); the TS mocked it, and so does this file (`Rpc`): a queued answer, or a real
Postgres error raised from inside the call (a DO block with the SQLSTATE, message, DETAIL and HINT the TS queued).
PostgREST's PGRST202 (a function missing from the schema cache) has no Fortknox equivalent; its case raises the
missing-function error Postgres itself gives (42883). A queued `{ error }` on the active-batch read is the table
being unreadable (renamed inside the test's transaction). The logger is the assertion surface for #2060, captured
with structlog.testing.capture_logs. The luhn and bank-account owner stubs are faked (payments_fakes)."""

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
from api.transactions.payments.batch_service import create_supplier_payment_batch, preview_supplier_payment_batch, render_supplier_payment_batch_file
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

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
  supplier_id = uuid4()
  await session.execute(
    text(f"INSERT INTO suppliers (id, user_id, company_id, {', '.join(supplier)}) VALUES (:id, :u, :c, {', '.join(f':{k}' for k in supplier)})"),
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
  return company, user.id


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


async def create(session: AsyncSession, world: tuple[UUID, UUID], items: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
  company_id, user_id = world
  return await create_supplier_payment_batch(session, company_id, user_id, {"format": "pain001", "items": items, **extra})


async def batch_writes(session: AsyncSession, company_id: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM supplier_payment_batches WHERE company_id = :c"), {"c": company_id})).scalar_one()


@pytest.mark.asyncio
class TestCreateSupplierPaymentBatch:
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
      "org_number": "556677-8899",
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

  async def test_fails_up_front_when_the_debtor_is_incomplete(self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch) -> None:
    await set_company(session, world[0], iban=None)
    rpc = Rpc(monkeypatch)
    result = await create(session, world, [{"supplier_invoice_id": str(uuid4())}])
    assert result == {"ok": False, "code": "debtor_incomplete", "missing": "iban"}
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

  async def test_requires_an_organisation_number_for_the_initgpty_orgid(
    self, session: AsyncSession, world: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await set_company(session, world[0], org_number=None)
    await session.execute(text("UPDATE company_settings SET org_number = NULL WHERE company_id = :c"), {"c": world[0]})
    rpc = Rpc(monkeypatch)
    result = await create(session, world, [{"supplier_invoice_id": str(uuid4())}])
    assert result == {"ok": False, "code": "debtor_incomplete", "missing": "org_number"}
    assert rpc.calls == []


class TestRenderSupplierPaymentBatchFile:
  def test_renders_a_deterministic_pain001_file_from_stored_rows_alone(self) -> None:
    batch = batch_row()
    items = [
      {
        "id": "item-1",
        "batch_id": batch["id"],
        "supplier_invoice_id": "inv-1",
        "amount": Decimal("737.5"),
        "payment_date": "2026-08-15",
        "payee_type": "bankgiro",
        "payee_bankgiro": "50501055",
        "payee_plusgiro": None,
        "payee_clearing": None,
        "payee_account": None,
        "payee_name": "Derome Bygg & Industri AB",
        "payee_city": None,
        "reference_type": "invoice_number",
        "reference": "CD3014794407",
        "created_at": "2026-08-10T12:00:00Z",
      }
    ]
    first = render_supplier_payment_batch_file(batch, items)
    second = render_supplier_payment_batch_file(batch, items)
    assert first["content"] == second["content"]
    assert f"<MsgId>{batch['msg_id']}</MsgId>" in first["content"]
    assert "<CreDtTm>2026-08-10T12:00:00Z</CreDtTm>" in first["content"]
    assert first["content_type"] == "application/xml; charset=utf-8"
    assert first["filename"] == "betalfil_20260810_b0000000.xml"

  def test_refuses_a_format_the_renderer_does_not_support(self) -> None:
    with pytest.raises(ValueError):
      render_supplier_payment_batch_file(batch_row(format="bg_lb"), [])
