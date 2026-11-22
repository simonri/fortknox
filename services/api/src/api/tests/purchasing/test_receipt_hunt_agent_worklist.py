"""Port of src/lib/receipt-hunt/__tests__/agent-worklist.test.ts (purchasing.api.04) over
api.expenses.receipt_hunt.agent_worklist.

The agent's worklist. What matters: both sources land in one list ranked on SEK value, a verifikat gets a searchable
name from what it books, a target that already has a staged link is not offered twice, and rows that never have a
mailed receipt are flagged instead of searched. As in the TS, the verifikat_without_documents RPC and the hunt's
fetchCandidateTransactions are mocked; the tables the TS mocked (pending_operations, company_inboxes,
supplier_invoices, transactions) are rows, pointing at verifikat the case does not build (FK checks off)."""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import service as bookkeeping_service
from api.companies.branding_config import get_branding
from api.expenses.receipt_hunt import hunt
from api.expenses.receipt_hunt.agent_worklist import resolve_agent_worklist
from api.models.user import User
from api.settings import settings
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.purchasing.test_document_claims import insert_operation
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

JE_SI, JE_BANK, JE_CLAIMED = str(uuid4()), str(uuid4()), str(uuid4())

VERIFIKAT = [
  {
    "journal_entry_id": JE_SI,
    "voucher_series": "A",
    "voucher_number": 217,
    "entry_date": "2026-03-10",
    "description": "Leverantörsfaktura 4411",
    "source_type": "supplier_invoice_registered",
    "gross_amount": Decimal(1249),
  },
  {
    "journal_entry_id": JE_BANK,
    "voucher_series": "A",
    "voucher_number": 218,
    "entry_date": "2026-03-12",
    "description": "Kortköp HETZNER ONLINE GMBH",
    "source_type": "bank_transaction",
    "gross_amount": Decimal(560),
  },
  {
    "journal_entry_id": JE_CLAIMED,
    "voucher_series": "A",
    "voucher_number": 219,
    "entry_date": "2026-03-13",
    "description": "Kortköp Clas Ohlson",
    "source_type": "bank_transaction",
    "gross_amount": Decimal(9999),
  },
]

UNBOOKED: dict[str, Any] = {
  "id": "tx-1",
  "company_id": "co-1",
  "date": "2026-03-15",
  "description": "GOOGLE WORKSPACE ACME",
  "merchant_name": None,
  "amount": -90,
  "currency": "USD",
  "amount_sek": -950,
  "exchange_rate": 10.55,
}


class Sources:
  """The mocked RPC answer and candidate transactions."""

  def __init__(self) -> None:
    self.rpc: Any = {"ok": True, "total_count": 3, "verifikat": VERIFIKAT}
    self.transactions: list[dict[str, Any]] = [UNBOOKED]


@pytest.fixture
def sources(monkeypatch: pytest.MonkeyPatch) -> Sources:
  s = Sources()

  async def rpc(*_args: Any) -> Any:
    return s.rpc

  async def candidates(*_args: Any) -> Any:
    return s.transactions

  monkeypatch.setattr(bookkeeping_service, "verifikat_without_documents", rpc)
  monkeypatch.setattr(hunt, "fetch_candidate_transactions", candidates)
  monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "in.example.test")
  return s


async def fixture(session: AsyncSession, company: UUID, user: User, *, claim: dict[str, Any] | None = None) -> None:
  """The TS fixture(): a staged link claiming je-claimed, the active inbox, the supplier invoice behind je-si and the
  bank row behind je-bank."""
  await insert_operation(
    session, company, user, uuid4(), "link_document_to_voucher", claim if claim is not None else {"journal_entry_id": JE_CLAIMED, "document_id": str(uuid4())}
  )
  # The company is provisioned with an active inbox; the case names its local part.
  await session.execute(text("UPDATE company_inboxes SET local_part = 'acme-7f3k' WHERE company_id = :c AND status = 'active'"), {"c": company})
  await session.execute(
    text("""
      INSERT INTO company_inboxes (company_id, local_part, status, slug_seed)
      SELECT :c, 'acme-7f3k', 'active', 'acme' WHERE NOT EXISTS (SELECT 1 FROM company_inboxes WHERE company_id = :c AND status = 'active')
    """),
    {"c": company},
  )
  async with replica(session):
    await insert_supplier_invoice(
      session,
      company,
      user.id,
      total=1249,
      currency="SEK",
      supplier_name="Kontorsgiganten AB",
      supplier_invoice_number="4411",
      registration_journal_entry_id=UUID(JE_SI),
    )
    await insert_transaction(session, company, user.id, amount=-49, currency="EUR", merchant_name="Hetzner", journal_entry_id=UUID(JE_BANK))


def key(item: dict[str, Any]) -> Any:
  return item["journal_entry_id"] or item["transaction_id"]


async def test_puts_unbooked_purchases_before_verifikat_each_ranked_on_sek_value(session: AsyncSession, company: UUID, user: User, sources: Sources) -> None:
  await fixture(session, company, user)
  result = await resolve_agent_worklist(session, company)
  # The unbooked USD 90 purchase leads although 1249 SEK is larger; then 1249 SEK before EUR 49 (560 SEK): foreign
  # amounts are ranked in kronor.
  assert [key(i) for i in result["items"]] == ["tx-1", JE_SI, JE_BANK]
  assert result["inbox_address"] == "acme-7f3k@in.example.test"


async def test_names_the_verifikat_after_the_supplier_invoice_or_bank_row_it_books(session: AsyncSession, company: UUID, user: User, sources: Sources) -> None:
  await fixture(session, company, user)
  items = (await resolve_agent_worklist(session, company))["items"]
  si = next(i for i in items if i["journal_entry_id"] == JE_SI)
  assert {k: si[k] for k in ("kind", "voucher", "counterparty", "invoice_number", "amount", "currency", "search_to")} == {
    "kind": "verifikat",
    "voucher": "A217",
    "counterparty": "Kontorsgiganten AB",
    "invoice_number": "4411",
    "amount": 1249,
    "currency": "SEK",
    "search_to": "2026-03-20",
  }
  bank = next(i for i in items if i["journal_entry_id"] == JE_BANK)
  assert {k: bank[k] for k in ("counterparty", "amount", "currency")} == {"counterparty": "Hetzner", "amount": 49, "currency": "EUR"}


async def test_skips_a_target_that_already_has_a_staged_or_settled_link(session: AsyncSession, company: UUID, user: User, sources: Sources) -> None:
  await fixture(session, company, user)
  result = await resolve_agent_worklist(session, company)
  assert not any(i["journal_entry_id"] == JE_CLAIMED for i in result["items"])
  # 3 verifikat minus the claimed one, plus the unbooked purchase.
  assert result["total_count"] == 3


async def test_skips_a_verifikat_claimed_inside_a_staged_bulk_link(session: AsyncSession, company: UUID, user: User, sources: Sources) -> None:
  await fixture(session, company, user, claim={"links": [{"document_id": str(uuid4()), "journal_entry_id": JE_BANK}]})
  items = (await resolve_agent_worklist(session, company))["items"]
  assert not any(i["journal_entry_id"] == JE_BANK for i in items)
  assert any(i["journal_entry_id"] == JE_CLAIMED for i in items)


async def test_points_at_the_vendor_portal_instead_of_the_mailbox_when_the_vendor_does_not_mail_invoices(
  session: AsyncSession, company: UUID, user: User, sources: Sources
) -> None:
  await fixture(session, company, user)
  items = (await resolve_agent_worklist(session, company))["items"]
  workspace = next(i for i in items if i["transaction_id"] == "tx-1")
  assert workspace["portal"] is not None
  assert (workspace["portal"]["vendor"], workspace["portal"]["url"]) == ("Google Workspace", "https://admin.google.com")
  si = next(i for i in items if i["journal_entry_id"] == JE_SI)
  assert si["portal"] is None


async def test_flags_rows_that_never_have_a_mailed_receipt(session: AsyncSession, company: UUID, user: User, sources: Sources) -> None:
  sources.transactions = [{**UNBOOKED, "id": "tx-tax", "description": "Skatteverket", "amount": -5000, "currency": "SEK", "amount_sek": -5000}]
  sources.rpc = {"ok": True, "total_count": 0, "verifikat": []}
  await fixture(session, company, user)
  items = (await resolve_agent_worklist(session, company))["items"]
  assert {k: items[0][k] for k in ("transaction_id", "mail_searchable", "portal")} == {"transaction_id": "tx-tax", "mail_searchable": False, "portal": None}


async def test_opens_the_window_45_days_back_for_a_payment_that_settles_an_invoice(session: AsyncSession, company: UUID, user: User, sources: Sources) -> None:
  await fixture(session, company, user)
  items = (await resolve_agent_worklist(session, company))["items"]
  # The invoice is mailed when it is issued and paid on the due date, so a symmetric window around the payment never
  # reaches it.
  invoice = next(i for i in items if i["journal_entry_id"] == JE_SI)
  assert invoice["search_from"] == "2026-01-24"
  assert invoice["search_to"] == "2026-03-20"
  # A card purchase invoiced nothing: it keeps the tight window.
  card = next(i for i in items if i["journal_entry_id"] == JE_BANK)
  assert card["search_from"] == "2026-03-02"


async def test_marks_a_restaurant_charge_as_one_that_may_carry_a_tip(session: AsyncSession, company: UUID, user: User, sources: Sources) -> None:
  sources.transactions = [{**UNBOOKED, "id": "tx-rest", "description": "JORA RESTAURANG AB", "currency": "SEK", "amount": -4002.9, "amount_sek": -4002.9}]
  sources.rpc = {"ok": True, "total_count": 0, "verifikat": []}
  await fixture(session, company, user)
  items = (await resolve_agent_worklist(session, company))["items"]
  assert (items[0]["transaction_id"], items[0]["tip_possible"]) == ("tx-rest", True)
  assert "fota" in items[0]["next_step"].lower()


async def test_gives_every_item_one_next_step_naming_where_the_receipt_is(session: AsyncSession, company: UUID, user: User, sources: Sources) -> None:
  sources.transactions = [
    {**UNBOOKED, "id": "tx-kivra", "description": "ICA MAXI", "currency": "SEK", "amount": -412.5, "amount_sek": -412.5},
    {**UNBOOKED, "id": "tx-tax", "description": "Skatteverket", "currency": "SEK", "amount": -5000, "amount_sek": -5000},
    UNBOOKED,
    {**UNBOOKED, "id": "tx-plain", "description": "POSTIZ", "currency": "SEK", "amount": -377.87, "amount_sek": -377.87},
  ]
  sources.rpc = {"ok": True, "total_count": 0, "verifikat": []}
  await fixture(session, company, user)
  items = (await resolve_agent_worklist(session, company))["items"]

  def step(id_: str) -> str:
    return next(i for i in items if i["transaction_id"] == id_)["next_step"]

  assert "Kivra" in step("tx-kivra")
  # The share target is this app: the TS's "välj Accounted" names the configured branding.
  assert step("tx-kivra").endswith(f"välj {get_branding().app_name}.")
  assert "lönespecifikationen" in step("tx-tax")
  assert "https://admin.google.com" in step("tx-1")
  assert "kvittoadressen" in step("tx-plain")
  # The sentence is an errand for the reader, never a report of what was tried.
  for item in items:
    lowered = item["next_step"].lower()
    assert not any(word in lowered for word in ("sökte", "hittade", "agent"))


async def test_honours_limit_and_answers_no_inbox_address_when_none_is_configured(
  session: AsyncSession, company: UUID, user: User, sources: Sources, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "")
  await fixture(session, company, user)
  result = await resolve_agent_worklist(session, company, limit=1)
  assert len(result["items"]) == 1
  assert result["total_count"] == 3
  assert result["inbox_address"] is None


async def test_throws_when_the_rpc_reports_not_ok(session: AsyncSession, company: UUID, user: User, sources: Sources) -> None:
  sources.rpc = {"ok": False, "code": "forbidden"}
  await fixture(session, company, user)
  with pytest.raises(RuntimeError, match="forbidden"):
    await resolve_agent_worklist(session, company)
