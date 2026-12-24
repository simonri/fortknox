"""api.transactions.payments.batch_operations (port of src/lib/payments/batch-operations.ts). Accounted has no test file
of its own for it (lib/operations' supplier-payment-batch tests exercise it through the doors, a later chunk); these
cases pin the port's statements against real rows: the dry-run create, cancel's compare-and-set, the detail read, the
progress read and the download stamp. list_payment_batches waits on public_v1's cursor codec (needs_stub)."""

import hashlib
import json
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account
from api.tests.banking.test_payments_batch_service import BANK_ACCOUNT, SVEA, SWEDBANK_IDS, insert_invoice, set_company
from api.transactions.payments.batch_operations import (
  PaymentBatchOperationContext,
  cancel_payment_batch,
  create_payment_batch,
  download_payment_batch_file,
  get_payment_batch,
  list_payment_batches,
  load_batch_progress,
  payee_of,
  staged_payee_label,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DEBTOR = {"name": "Testbolaget AB", "org_number": "556677-8899", "iban": "SE3550000000054910000003", "bic": "ESSESESS"}


@pytest_asyncio.fixture
async def ctx(session: AsyncSession, company: UUID, user: User) -> PaymentBatchOperationContext:
  await set_company(session, company)
  return PaymentBatchOperationContext(session=session, company_id=company, user_id=user.id)


async def insert_batch(
  ctx: PaymentBatchOperationContext, invoice_id: str, *, status: str = "created", format_: str = "pain001", debtor: dict[str, Any] = DEBTOR
) -> str:
  batch_id = uuid4()
  await ctx.session.execute(
    text("""
      INSERT INTO supplier_payment_batches (id, company_id, user_id, format, status, total_amount, item_count, msg_id, debtor_snapshot, created_at)
      VALUES (:id, :c, :u, :f, :s, 737.5, 1, 'FORTKNOX-5566778899-BAAAA', CAST(:d AS jsonb), CAST(CAST(:t AS text) AS timestamptz))
    """),
    {"id": batch_id, "c": ctx.company_id, "u": ctx.user_id, "f": format_, "s": status, "d": json.dumps(debtor), "t": "2026-08-10T12:00:00Z"},
  )
  await ctx.session.execute(
    text("""
      INSERT INTO supplier_payment_batch_items (batch_id, company_id, supplier_invoice_id, amount, payment_date, payee_type, payee_bankgiro, payee_name,
                                                reference_type, reference)
      VALUES (:b, :c, :i, 737.5, '2099-08-20', 'bankgiro', '50501055', 'Derome Bygg & Industri AB', 'invoice_number', 'CD3014794407')
    """),
    {"b": batch_id, "c": ctx.company_id, "i": invoice_id},
  )
  return str(batch_id)


def test_staged_payee_label_masks_a_bank_account() -> None:
  assert staged_payee_label({"type": "bank_account", "clearing": "3300", "account": "000123456"}) == "3300 ****3456"
  assert staged_payee_label({"type": "bankgiro", "bankgiro": "50501055"}) == "BG 5050-1055"
  assert payee_of({"payee_type": "plusgiro", "payee_plusgiro": None}) == {"type": "plusgiro", "plusgiro": ""}


@pytest.mark.asyncio
class TestBatchOperations:
  async def test_the_dry_run_create_previews_and_writes_nothing(self, ctx: PaymentBatchOperationContext) -> None:
    inv = await insert_invoice(ctx.session, ctx.company_id, ctx.user_id)  # type: ignore[arg-type]
    outcome = await create_payment_batch(ctx, {"items": [{"supplier_invoice_id": inv}]}, dry_run=True)
    assert outcome.ok and outcome.dry_run
    preview: dict[str, Any] = outcome.preview
    assert preview["item_count"] == 1
    assert preview["total_amount"] == Decimal("737.5")
    assert preview["items"][0]["payee"]["label"] == "BG 5050-1055"
    assert len(preview["items"][0]["payee"]["fingerprint"]) == 64
    count = (await ctx.session.execute(text("SELECT count(*) FROM supplier_payment_batches WHERE company_id = :c"), {"c": ctx.company_id})).scalar_one()
    assert count == 0

  async def test_a_refused_plan_answers_the_registry_code(self, ctx: PaymentBatchOperationContext) -> None:
    outcome = await create_payment_batch(ctx, {"items": [{"supplier_invoice_id": str(uuid4())}]}, dry_run=True)
    assert outcome.code == "SI_BATCH_INELIGIBLE_INVOICE"

  async def test_cancel_is_a_compare_and_set_on_created(self, ctx: PaymentBatchOperationContext) -> None:
    inv = await insert_invoice(ctx.session, ctx.company_id, ctx.user_id)  # type: ignore[arg-type]
    batch_id = await insert_batch(ctx, inv)
    dry = await cancel_payment_batch(ctx, batch_id, dry_run=True)
    assert dry.ok and dry.preview["status"] == {"from": "created", "to": "cancelled"}
    assert dry.preview["file_downloaded"] is False
    first = await cancel_payment_batch(ctx, batch_id, dry_run=False)
    assert first.ok and first.data["status"] == "cancelled"
    second = await cancel_payment_batch(ctx, batch_id, dry_run=False)
    assert second.code == "SI_BATCH_ALREADY_CANCELLED"
    assert (await cancel_payment_batch(ctx, "not-a-uuid", dry_run=False)).code == "SI_BATCH_NOT_FOUND"
    assert (await cancel_payment_batch(ctx, str(uuid4()), dry_run=True)).code == "SI_BATCH_NOT_FOUND"

  async def test_get_joins_the_live_invoice_state(self, ctx: PaymentBatchOperationContext) -> None:
    inv = await insert_invoice(ctx.session, ctx.company_id, ctx.user_id)  # type: ignore[arg-type]
    batch_id = await insert_batch(ctx, inv)
    outcome = await get_payment_batch(ctx, batch_id)
    assert outcome.ok
    item = outcome.data["items"][0]
    assert str(item["invoice"]["id"]) == inv
    assert item["invoice"]["remaining_amount"] == Decimal("737.5")
    assert (await get_payment_batch(ctx, str(uuid4()))).code == "SI_BATCH_NOT_FOUND"

  async def test_progress_counts_settled_members(self, ctx: PaymentBatchOperationContext) -> None:
    inv = await insert_invoice(ctx.session, ctx.company_id, ctx.user_id, remaining_amount=Decimal("0.004"))  # type: ignore[arg-type]
    batch_id = await insert_batch(ctx, inv)
    progress = await load_batch_progress(ctx.session, ctx.company_id, [batch_id])
    assert progress.settled_counts == {batch_id: 1}
    assert progress.invoice_ids_by_batch == {batch_id: [inv]}

  async def test_download_renders_the_file_and_stamps_the_batch(self, ctx: PaymentBatchOperationContext) -> None:
    inv = await insert_invoice(ctx.session, ctx.company_id, ctx.user_id)  # type: ignore[arg-type]
    batch_id = await insert_batch(ctx, inv)
    outcome = await download_payment_batch_file(ctx, batch_id)
    assert outcome.ok
    assert "<MsgId>FORTKNOX-5566778899-BAAAA</MsgId>" in outcome.data["content"]
    assert "<CreDtTm>2026-08-10T12:00:00Z</CreDtTm>" in outcome.data["content"]
    assert outcome.data["filename"] == f"betalfil_20260810_{batch_id.replace('-', '')[:8]}.xml"
    assert outcome.data["download_count"] == 1
    row = (await ctx.session.execute(text("SELECT download_count, file_generated_at FROM supplier_payment_batches WHERE id = :id"), {"id": batch_id})).one()
    assert row.download_count == 1 and row.file_generated_at is not None
    await cancel_payment_batch(ctx, batch_id, dry_run=False)
    assert (await download_payment_batch_file(ctx, batch_id)).code == "SI_BATCH_CANCELLED"

  @pytest.mark.needs_stub("api.public_v1.service.decode_default_cursor")
  async def test_list_is_newest_first_with_progress(self, ctx: PaymentBatchOperationContext) -> None:
    inv = await insert_invoice(ctx.session, ctx.company_id, ctx.user_id)  # type: ignore[arg-type]
    batch_id = await insert_batch(ctx, inv)
    outcome = await list_payment_batches(ctx, {"status": "all", "limit": 10})
    assert outcome.ok
    assert [str(b["id"]) for b in outcome.data["batches"]] == [batch_id]
    assert outcome.data["next_cursor"] is None

  async def test_an_iban_refusal_names_the_paying_account_and_where_to_fill_it_in(self, ctx: PaymentBatchOperationContext) -> None:
    await set_company(ctx.session, ctx.company_id, iban=None)  # type: ignore[arg-type]
    await insert_cash_account(ctx.session, ctx.company_id, name="Företagskonto", is_primary=True)  # type: ignore[arg-type]
    inv = await insert_invoice(ctx.session, ctx.company_id, ctx.user_id)  # type: ignore[arg-type]
    outcome = await create_payment_batch(ctx, {"items": [{"supplier_invoice_id": inv}]}, dry_run=True)
    assert outcome.code == "SI_BATCH_DEBTOR_INCOMPLETE"
    assert outcome.message_sv is not None and outcome.message_sv.startswith("Betalfilen betalar från Företagskonto (1930), men kontot saknar IBAN.")
    assert (outcome.details["missing"], outcome.details["account"]["ledger_account"]) == ("iban", "1930")

  async def test_a_giro_payee_through_swedbanks_iso2_agreement_is_refused_in_words(self, ctx: PaymentBatchOperationContext) -> None:
    await set_company(ctx.session, ctx.company_id, bic="SWEDSESS", **SWEDBANK_IDS)  # type: ignore[arg-type]
    bankgiro = await insert_invoice(ctx.session, ctx.company_id, ctx.user_id)  # type: ignore[arg-type]
    outcome = await create_payment_batch(ctx, {"items": [{"supplier_invoice_id": bankgiro}]}, dry_run=True)
    assert outcome.code == "SI_BATCH_INELIGIBLE_INVOICE"
    assert outcome.message_sv is not None and outcome.message_sv.startswith("Swedbanks ISO 2.0-avtal betalar bara till bankkonton")
    assert outcome.details == {"invoices": [{"id": bankgiro, "reason": "swedbank_iso2_giro_payee"}]}

    # Mixed with another reason, the registry sentence stands.
    paid = await insert_invoice(ctx.session, ctx.company_id, ctx.user_id, status="paid", remaining_amount=0)  # type: ignore[arg-type]
    mixed = await create_payment_batch(ctx, {"items": [{"supplier_invoice_id": bankgiro}, {"supplier_invoice_id": paid}]}, dry_run=True)
    assert (mixed.code, mixed.message_sv) == ("SI_BATCH_INELIGIBLE_INVOICE", None)

  async def test_a_bank_account_payee_is_refused_in_words_where_the_bank_takes_only_an_lb_file(self, ctx: PaymentBatchOperationContext) -> None:
    await set_company(ctx.session, ctx.company_id, **SVEA)  # type: ignore[arg-type]
    inv = await insert_invoice(ctx.session, ctx.company_id, ctx.user_id, supplier=BANK_ACCOUNT)  # type: ignore[arg-type]
    outcome = await create_payment_batch(ctx, {"items": [{"supplier_invoice_id": inv}]}, dry_run=True)
    assert outcome.code == "SI_BATCH_INELIGIBLE_INVOICE"
    assert outcome.message_sv is not None and outcome.message_sv.startswith("Företagets bank tar bara emot Bankgirots LB-fil")
    assert outcome.details == {"invoices": [{"id": inv, "reason": "lb_bank_account_payee"}]}

  async def test_the_preview_names_the_lb_form_the_bank_takes(self, ctx: PaymentBatchOperationContext) -> None:
    await set_company(ctx.session, ctx.company_id, **SVEA)  # type: ignore[arg-type]
    inv = await insert_invoice(ctx.session, ctx.company_id, ctx.user_id)  # type: ignore[arg-type]
    preview = (await create_payment_batch(ctx, {"items": [{"supplier_invoice_id": inv}]}, dry_run=True)).preview
    assert preview["format"] == "bg_lb"
    assert "a Bankgirot LB file, the only form the company's bank takes" in preview["note"]

  async def test_an_lb_download_is_hashed_over_the_latin1_bytes_the_bank_takes(self, ctx: PaymentBatchOperationContext) -> None:
    inv = await insert_invoice(ctx.session, ctx.company_id, ctx.user_id)  # type: ignore[arg-type]
    batch_id = await insert_batch(ctx, inv, format_="bg_lb", debtor={**DEBTOR, "bic": "SVEASESS", "bankgiro": "9912346"})
    data = (await download_payment_batch_file(ctx, batch_id)).data
    assert (data["charset"], data["content_type"]) == ("iso-8859-1", "text/plain; charset=iso-8859-1")
    assert data["filename"].endswith(".txt")
    assert "LEVERANTÖRSBETALNINGAR" in data["content"]
    assert data["sha256"] == hashlib.sha256(data["content"].encode("iso-8859-1")).hexdigest()
