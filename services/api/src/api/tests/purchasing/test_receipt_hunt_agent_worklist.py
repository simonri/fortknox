"""Port of src/lib/receipt-hunt/__tests__/agent-worklist.test.ts (31) over
api.expenses.receipt_hunt.agent_worklist.

The agent's worklist. What matters: both sources land in one list ranked on SEK value, a verifikat gets a searchable
name from what it books, a target that already has a staged link is not offered twice, and rows that never have a
mailed receipt are flagged instead of searched. As in the TS, the verifikat_without_documents RPC and
fetchPurchasesWithoutUnderlag are mocked; the tables the TS mocked (pending_operations, company_inboxes,
supplier_invoices, transactions, journal_entry_lines and the rest) are rows, pointing at verifikat the case does not build
(FK checks off)."""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_OID, UUID, uuid4, uuid5

import pytest
from api.bookkeeping import service as bookkeeping_service
from api.companies.branding_config import get_branding
from api.expenses.receipt_hunt.agent_worklist import (
  UNDERLAG_ARCHIVED_ELSEWHERE_REASON,
  AgentWorklistItem,
  next_step_kind,
  resolve_agent_worklist,
  verifikat_next_step_kinds,
)
from api.models.user import User
from api.settings import settings
from api.tests.banking.categorize_fakes import insert_row
from api.tests.banking.conftest import insert_document, insert_transaction, replica
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.purchasing.test_document_claims import insert_operation
from api.transactions import purchases_without_underlag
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


NO_VERIFIKAT = {"ok": True, "total_count": 0, "verifikat": []}
STRIPE_STEP = "Logga in på Stripe och ladda ner underlaget: månadsfakturan för Stripes avgifter, saldorapporten för övriga rader."
NO_PURCHASE_STEP = "Inget inköp, så inget kvitto: underlaget är kontoutdraget eller betalleverantörens rapport."


def je(n: int) -> str:
  """The id of the case's verifikat number n (the TS's `je-${n}`)."""
  return str(uuid5(NAMESPACE_OID, f"je-{n}"))


def rpc_row(n: int, description: str, gross: int) -> dict[str, Any]:
  """One verifikat_without_documents row."""
  return {
    "journal_entry_id": je(n),
    "voucher_series": "A",
    "voucher_number": n,
    "entry_date": "2026-09-29",
    "description": description,
    "source_type": "bank_transaction",
    "gross_amount": Decimal(gross),
  }


class Sources:
  """The mocked RPC answer (one, or one per p_offset) and purchases without underlag, and the arguments of each call."""

  def __init__(self) -> None:
    self.rpc: Any = {"ok": True, "total_count": 3, "verifikat": VERIFIKAT}
    self.pages: dict[int, Any] = {}
    self.transactions: list[dict[str, Any]] = [UNBOOKED]
    self.rpc_calls: list[dict[str, Any]] = []
    self.purchase_calls: list[tuple[Any, ...]] = []


@pytest.fixture
def sources(monkeypatch: pytest.MonkeyPatch) -> Sources:
  s = Sources()

  async def rpc(_session: Any, _company: Any, since: Any = None, min_amount: Any = 0, limit: int = 25, offset: int = 0, until: Any = None) -> Any:
    s.rpc_calls.append({"since": since, "min_amount": min_amount, "limit": limit, "offset": offset, "until": until})
    return s.pages.get(offset, s.rpc)

  async def purchases(_session: Any, *args: Any) -> Any:
    s.purchase_calls.append(args)
    return s.transactions

  monkeypatch.setattr(bookkeeping_service, "verifikat_without_documents", rpc)
  monkeypatch.setattr(purchases_without_underlag, "fetch_purchases_without_underlag", purchases)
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


async def test_points_at_the_companys_own_portal_for_a_supplier_it_added_and_says_so_in_the_next_step(
  session: AsyncSession, company: UUID, user: User, sources: Sources
) -> None:
  await fixture(session, company, user)
  url = "https://mina.kontorsgiganten.se/fakturor"
  await insert_row(session, "company_portals", company_id=company, counterparty_key="kontorsgiganten", vendor_name="Kontorsgiganten", url=url)
  items = (await resolve_agent_worklist(session, company))["items"]
  si = next(i for i in items if i["journal_entry_id"] == JE_SI)
  assert si["portal"] == {"vendor": "Kontorsgiganten", "url": url, "note": None}
  assert si["next_step"] == f"Logga in på Kontorsgiganten och ladda ner fakturan: {url}"
  # The directory still answers for the rest.
  workspace = next(i for i in items if i["transaction_id"] == "tx-1")
  assert workspace["portal"] is not None
  assert workspace["portal"]["vendor"] == "Google Workspace"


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
  sources.transactions = [{**UNBOOKED, "id": "tx-rest", "description": "EXEMPEL RESTAURANG AB", "currency": "SEK", "amount": -4002.9, "amount_sek": -4002.9}]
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


async def test_pages_with_offset_and_next_offset_over_one_stable_ranking(session: AsyncSession, company: UUID, user: User, sources: Sources) -> None:
  # Feedback seq 957595.
  await fixture(session, company, user)
  full = await resolve_agent_worklist(session, company)
  assert "next_offset" not in full

  first = await resolve_agent_worklist(session, company, limit=2)
  assert first.get("next_offset") == 2
  second = await resolve_agent_worklist(session, company, limit=2, offset=2)
  assert "next_offset" not in second

  assert [key(i) for i in (*first["items"], *second["items"])] == [key(i) for i in full["items"]]
  assert second["total_count"] == full["total_count"]


async def test_answers_an_empty_page_past_the_end_instead_of_wrapping_around(session: AsyncSession, company: UUID, user: User, sources: Sources) -> None:
  await fixture(session, company, user)
  result = await resolve_agent_worklist(session, company, limit=5, offset=10)
  assert result["items"] == []
  assert "next_offset" not in result


async def test_ranks_over_more_than_one_rpc_page_so_an_older_large_verifikat_is_reachable(session: AsyncSession, company: UUID, sources: Sources) -> None:
  # The RPC returns at most 100 rows, most recent first. The worklist used to rank only that first page, so nothing past it
  # could ever be worked.
  recent = [rpc_row(n, "Kortköp", 99 + n) for n in range(1, 101)]
  older = [rpc_row(101, "Kortköp", 50_000), *(rpc_row(102 + i, "Kortköp", 10) for i in range(19))]
  sources.pages = {0: {"ok": True, "total_count": 120, "verifikat": recent}, 100: {"ok": True, "total_count": 120, "verifikat": older}}
  sources.transactions = []

  result = await resolve_agent_worklist(session, company, limit=100)

  assert [call["offset"] for call in sources.rpc_calls] == [0, 100]
  assert result["items"][0]["journal_entry_id"] == je(101)
  assert result["total_count"] == 120
  assert result.get("next_offset") == 100
  rest = await resolve_agent_worklist(session, company, limit=100, offset=100)
  assert len(rest["items"]) == 20
  assert "next_offset" not in rest


async def test_lists_every_unbooked_purchase_without_underlag_whatever_its_amount_or_currency(
  session: AsyncSession, company: UUID, user: User, sources: Sources
) -> None:
  # crm#1785: the nightly hunt's 100 kr floor is a cost bound on its own mail search, and it read a USD or EUR row's own
  # amount as kronor: these three were all left out of an agent's worklist.
  sources.transactions = [
    {**UNBOOKED, "id": "tx-sek-small", "description": "KORTKÖP FIGMA", "currency": "SEK", "amount": -8, "amount_sek": None},
    {**UNBOOKED, "id": "tx-usd", "description": "CARD-1 Card transaction of 8.00 USD issued by Notion Labs NOTION.SO", "amount": -8, "amount_sek": -77.41},
    {
      **UNBOOKED,
      "id": "tx-eur",
      "description": "CARD-2 Card transaction of 12.00 EUR issued by Scaleway PARIS",
      "currency": "EUR",
      "amount": -12,
      "amount_sek": -133.04,
    },
  ]
  sources.rpc = NO_VERIFIKAT
  await fixture(session, company, user)
  result = await resolve_agent_worklist(session, company)
  # The Underlag page's own list, asked without a floor of its own.
  assert sources.purchase_calls == [(company,)]
  # Ranked in kronor: EUR 12 over USD 8 over 8 kr.
  assert [i["transaction_id"] for i in result["items"]] == ["tx-eur", "tx-usd", "tx-sek-small"]
  usd = result["items"][1]
  assert (usd["amount"], usd["currency"], usd["mail_searchable"]) == (8, "USD", True)
  assert result["total_count"] == 3


async def test_sends_no_mail_search_for_a_payment_providers_own_fee_and_conversion_rows(
  session: AsyncSession, company: UUID, user: User, sources: Sources
) -> None:
  sources.transactions = [
    {**UNBOOKED, "id": "tx-card", "description": "CARD-3 Card transaction of 10.00 USD issued by Linear Orbit LINEAR.APP", "amount": -10},
    {**UNBOOKED, "id": "tx-fee-card", "description": "FEE-CARD-3 Wise Charges for: CARD-3", "amount": -0.5},
    # A fee on a transfer carries the transfer's payee as its merchant name.
    {**UNBOOKED, "id": "tx-fee-transfer", "description": "FEE-TRANSFER-4 USD 1200", "merchant_name": "Acme Consulting", "amount": -1.2},
    {**UNBOOKED, "id": "tx-convert", "description": "BALANCE-5 Converted 1,000.00 USD to 9,800.00 SEK (fee: 4.20 USD)", "amount": -1000},
  ]
  sources.rpc = NO_VERIFIKAT
  await fixture(session, company, user)
  items = {i["transaction_id"]: i for i in (await resolve_agent_worklist(session, company))["items"]}
  for id_ in ("tx-fee-card", "tx-fee-transfer", "tx-convert"):
    assert (items[id_]["mail_searchable"], items[id_]["portal"]) == (False, None)
    assert "betalleverantörens rapport" in items[id_]["next_step"]
  # The purchase the fee belongs to still has a receipt to find.
  assert items["tx-card"]["mail_searchable"] is True
  assert "kvittoadressen" in items["tx-card"]["next_step"]


async def test_sends_no_mail_search_for_stripes_own_rows_on_the_stripe_balance(session: AsyncSession, company: UUID, user: User, sources: Sources) -> None:
  stripe = {**UNBOOKED, "currency": "SEK", "amount_sek": None, "import_source": "stripe"}
  sources.transactions = [
    {**stripe, "id": "tx-stripe-fee", "description": "Stripe-avgift (Stripe-betalning Anna Exempel)", "amount": -85.38},
    {**stripe, "id": "tx-stripe-usage", "description": "Stripe: Billing - Usage Fee (2026-11-12)", "amount": -198.67},
    {**stripe, "id": "tx-stripe-tax", "description": "Stripe: Automatic Taxes (2026-11-12): Automatic tax", "amount": -141.91},
    {**stripe, "id": "tx-stripe-refund", "description": "Stripe-återbetalning", "amount": -2498.75},
    # The payer's name is the company's customer, never a merchant to search for.
    {**stripe, "id": "tx-stripe-cafe", "description": "Stripe-avgift (Stripe-betalning Café Exempel AB)", "amount": -85.38},
    # Paid through Stripe at another merchant, on the bank account: a purchase with a receipt.
    {**stripe, "id": "tx-bank-card", "description": "STRIPE* EXEMPELTJANST", "amount": -299, "import_source": "enable_banking"},
  ]
  sources.rpc = NO_VERIFIKAT
  await fixture(session, company, user)
  items = {i["transaction_id"]: i for i in (await resolve_agent_worklist(session, company))["items"]}
  bank_card = items.pop("tx-bank-card")
  assert len(items) == 5
  for item in items.values():
    assert (item["mail_searchable"], item["portal"], item["next_step"]) == (False, None, STRIPE_STEP)
  assert bank_card["mail_searchable"] is True
  assert "kvittoadressen" in bank_card["next_step"]


async def test_takes_an_until_inclusive_for_both_sources(session: AsyncSession, company: UUID, user: User, sources: Sources) -> None:
  sources.transactions = [
    {**UNBOOKED, "id": "tx-before", "date": "2026-02-27"},
    {**UNBOOKED, "id": "tx-first", "date": "2026-03-01"},
    {**UNBOOKED, "id": "tx-last", "date": "2026-03-31"},
    {**UNBOOKED, "id": "tx-after", "date": "2026-04-01"},
  ]
  await fixture(session, company, user)
  result = await resolve_agent_worklist(session, company, since="2026-03-01", until="2026-03-31")
  assert sources.rpc_calls == [{"since": "2026-03-01", "min_amount": 0, "limit": 100, "offset": 0, "until": "2026-03-31"}]
  assert sorted(i["transaction_id"] for i in result["items"] if i["transaction_id"]) == ["tx-first", "tx-last"]
  # 3 verifikat minus the claimed one, plus the two purchases inside the month.
  assert result["total_count"] == 4


async def test_reads_the_rpc_as_before_when_no_until_is_given(session: AsyncSession, company: UUID, user: User, sources: Sources) -> None:
  await fixture(session, company, user)
  await resolve_agent_worklist(session, company, since="2026-03-01")
  assert sources.rpc_calls[0]["until"] is None


async def test_throws_when_the_rpc_reports_not_ok(session: AsyncSession, company: UUID, user: User, sources: Sources) -> None:
  sources.rpc = {"ok": False, "code": "forbidden"}
  await fixture(session, company, user)
  with pytest.raises(RuntimeError, match="forbidden"):
    await resolve_agent_worklist(session, company)


# What a verifikat booked, shaped like the rows of a trial run (2026-10-28): the bank rows behind them had no merchant name,
# so each verifikat was read by its description, and the lines say what it actually booked.

type Line = tuple[int, str, int, int]  # verifikat number, account, debit, credit


async def insert_lines(session: AsyncSession, lines: list[Line]) -> None:
  for n, account_number, debit, credit in lines:
    await insert_row(session, "journal_entry_lines", journal_entry_id=UUID(je(n)), account_number=account_number, debit_amount=debit, credit_amount=credit)


async def insert_nameless_bank_rows(session: AsyncSession, company: UUID, user: User, rows: list[dict[str, Any]]) -> None:
  """The bank row exists but names nobody: Swedbank leaves merchant_name empty."""
  async with replica(session):
    for row in rows:
      await insert_transaction(session, company, user.id, amount=-row["gross_amount"], journal_entry_id=UUID(row["journal_entry_id"]))


async def insert_voucher_link(session: AsyncSession, company: UUID, user: User, n: int, import_source: str) -> None:
  """A bank row of the feed booked on the verifikat through transaction_voucher_links alone, as a samlingsverifikat's."""
  tx = await insert_transaction(session, company, user.id, amount=-100, import_source=import_source)
  await insert_row(
    session,
    "transaction_voucher_links",
    user_id=user.id,
    company_id=company,
    transaction_id=tx,
    journal_entry_id=UUID(je(n)),
    allocated_amount=-100,
  )


async def worklist(
  session: AsyncSession, company: UUID, user: User, sources: Sources, rows: list[dict[str, Any]], lines: list[Line]
) -> dict[int, AgentWorklistItem]:
  sources.transactions = []
  sources.rpc = {"ok": True, "total_count": len(rows), "verifikat": rows}
  await insert_nameless_bank_rows(session, company, user, rows)
  await insert_lines(session, lines)
  items = (await resolve_agent_worklist(session, company))["items"]
  numbers = {row["journal_entry_id"]: row["voucher_number"] for row in rows}
  return {numbers[item["journal_entry_id"]]: item for item in items}


async def test_searches_mail_for_a_purchase_whose_description_notes_its_vat(session: AsyncSession, company: UUID, user: User, sources: Sources) -> None:
  items = await worklist(
    session,
    company,
    user,
    sources,
    [
      rpc_row(1, "Flyg SF KLM · KLM flyg Stockholm-New York, tjänsteresa. Utrikes flyg 0% moms. Kvitto saknas i Fortknox.", 12000),
      rpc_row(2, "Partners on Booking BV K1234 · Booking.com, logi tjänsteresa. Utländsk logi, ingen avdragsgill moms.", 9000),
      rpc_row(3, "ANTHROPIC* CLAUDE SUB SAN FRANCISCO · Claude-abonnemang. Omvänd skattskyldighet.", 2000),
      rpc_row(4, "OPENAI *CHATGPT SUBSCR K1234 · ChatGPT Pro. 0% debiterad moms: omvänd skattskyldighet.", 1800),
    ],
    [
      *[(1, "1930", 0, 12000), (1, "5890", 12000, 0)],
      *[(2, "1930", 0, 9000), (2, "5890", 9000, 0)],
      *[(3, "1930", 0, 2000), (3, "2614", 0, 500), (3, "2645", 500, 0), (3, "5420", 2000, 0)],
      *[(4, "1930", 0, 1800), (4, "2614", 0, 450), (4, "2645", 450, 0), (4, "5420", 1800, 0)],
    ],
  )
  for n in (1, 2, 3):
    assert items[n]["mail_searchable"] is True
    assert items[n]["next_step"] == "Leta i mejlen och vidarebefordra kvittot till kvittoadressen."
  portal = items[4]["portal"]
  assert items[4]["mail_searchable"] is True
  assert portal is not None
  assert portal["vendor"] == "OpenAI"


async def test_skips_a_share_issue_a_move_against_an_equity_account_and_a_sales_verifikat_they_bought_nothing(
  session: AsyncSession, company: UUID, user: User, sources: Sources
) -> None:
  items = await worklist(
    session,
    company,
    user,
    sources,
    [
      rpc_row(11, "SWED260727ABCDEF · Inbetalning nyemission. Omförs till 2081/2097 vid registrering.", 100000),
      rpc_row(13, "Överföring internt · Intern överföring 1931 -> 1930, motsvarande insättning bokad mot 2082.", 60000),
      rpc_row(14, "Stripe kortförsäljning 2026-10-27, samlingsverifikat (6 betalningar)", 5000),
    ],
    [
      *[(11, "1931", 100000, 0), (11, "2082", 0, 100000)],
      *[(13, "1931", 0, 60000), (13, "2082", 60000, 0)],
      *[(14, "1686", 5000, 0), (14, "2611", 0, 1000), (14, "3001", 0, 4000)],
    ],
  )
  assert sorted(items) == [11, 13, 14]
  for item in items.values():
    assert (item["mail_searchable"], item["portal"], item["next_step"]) == (False, None, NO_PURCHASE_STEP)


async def test_leaves_out_a_transfer_between_own_accounts_whatever_it_is_called_and_counts_it_out_of_the_total(
  session: AsyncSession, company: UUID, sources: Sources
) -> None:
  # The bank statement is its underlag: nothing is missing, so it is no errand for the hunt at all.
  rows = [
    rpc_row(12, "Omklassificering av intern överföring sparkonto till företagskonto.", 80000),
    rpc_row(15, "Lön till lönekontot", 40000),
    rpc_row(16, "Kortköp Kontorsgiganten", 5000),
  ]
  sources.transactions = []
  sources.rpc = {"ok": True, "total_count": 3, "verifikat": rows}
  await insert_lines(
    session,
    [
      *[(12, "1930", 0, 80000), (12, "1940", 80000, 0)],
      *[(15, "1930", 0, 40000), (15, "1941", 39990, 0), (15, "6570", 10, 0)],
      *[(16, "5410", 4000, 0), (16, "2640", 1000, 0), (16, "1930", 0, 5000)],
    ],
  )
  result = await resolve_agent_worklist(session, company)
  assert [i["journal_entry_id"] for i in result["items"]] == [je(16)]
  assert result["total_count"] == 1


async def test_names_stripes_report_for_a_verifikat_booked_from_the_stripe_feed(session: AsyncSession, company: UUID, user: User, sources: Sources) -> None:
  # Through a voucher link (the day's sales as one samlingsverifikat) or the row's own pointer.
  rows = [
    rpc_row(17, "Stripe kortförsäljning 2026-10-27, samlingsverifikat (6 betalningar)", 5000),
    rpc_row(18, "Stripe-utbetalning", 4000),
    rpc_row(19, "Försäljning kassa", 3000),
  ]
  sources.transactions = []
  sources.rpc = {"ok": True, "total_count": 3, "verifikat": rows}
  async with replica(session):
    await insert_transaction(session, company, user.id, amount=-4000, journal_entry_id=UUID(je(18)), import_source="stripe")
  await insert_voucher_link(session, company, user, 17, "stripe")
  await insert_voucher_link(session, company, user, 19, "enable_banking")
  await insert_lines(
    session,
    [
      *[(17, "1686", 5000, 0), (17, "2611", 0, 1000), (17, "3001", 0, 4000)],
      *[(18, "1930", 4000, 0), (18, "1686", 0, 4000)],
      *[(19, "1930", 3000, 0), (19, "2611", 0, 600), (19, "3001", 0, 2400)],
    ],
  )
  items = {i["journal_entry_id"]: i for i in (await resolve_agent_worklist(session, company))["items"]}
  for n in (17, 18):
    assert (items[je(n)]["mail_searchable"], items[je(n)]["portal"], items[je(n)]["next_step"]) == (False, None, STRIPE_STEP)
  assert items[je(19)]["next_step"] == NO_PURCHASE_STEP


async def test_reads_the_same_errand_from_the_rpc_rows_alone(session: AsyncSession, company: UUID, user: User) -> None:
  # For the missing-underlag list and the VAT close check.
  rows = [
    rpc_row(1, "Flyg SF KLM · KLM flyg Stockholm-New York, tjänsteresa.", 12000),
    rpc_row(12, "Omklassificering av intern överföring sparkonto till företagskonto.", 80000),
    rpc_row(14, "Stripe kortförsäljning 2026-10-27, samlingsverifikat (6 betalningar)", 5000),
    rpc_row(17, "Stripe kortförsäljning 2026-10-28, samlingsverifikat (4 betalningar)", 5000),
    rpc_row(21, "Inbetalning skat BG 0000050501055 · Inbetalning till skattekontot, avser AGI juli", 30000),
  ]
  await insert_nameless_bank_rows(session, company, user, rows)
  await insert_voucher_link(session, company, user, 17, "stripe")
  await insert_lines(
    session,
    [
      *[(1, "1930", 0, 12000), (1, "5890", 12000, 0)],
      *[(12, "1930", 0, 80000), (12, "1940", 80000, 0)],
      *[(14, "1686", 5000, 0), (14, "2611", 0, 1000), (14, "3001", 0, 4000)],
      *[(17, "1686", 5000, 0), (17, "2611", 0, 1000), (17, "3001", 0, 4000)],
      *[(21, "1630", 30000, 0), (21, "1930", 0, 30000)],
    ],
  )
  # Number 14 is the same sale as 17 without a row of the Stripe feed behind it: read on its lines alone, it bought nothing.
  assert await verifikat_next_step_kinds(session, company, rows) == {
    je(1): "mail",
    je(12): "own_transfer",
    je(14): "no_purchase",
    je(17): "stripe",
    je(21): "not_mail",
  }
  assert await verifikat_next_step_kinds(session, company, []) == {}


async def test_keeps_the_skattekonto_errand_for_a_tax_payment_and_lets_the_words_decide_on_salary(
  session: AsyncSession, company: UUID, user: User, sources: Sources
) -> None:
  items = await worklist(
    session,
    company,
    user,
    sources,
    [
      rpc_row(21, "Inbetalning skat BG 0000050501055 · Inbetalning till skattekontot, avser AGI juli", 30000),
      rpc_row(22, "Löneutbetalning: 2026.K.08 - anställd: 1", 40000),
    ],
    [
      *[(21, "1630", 30000, 0), (21, "1930", 0, 30000)],
      *[(22, "7210", 52000, 0), (22, "2710", 0, 12000), (22, "1930", 0, 40000)],
    ],
  )
  for n in (21, 22):
    assert items[n]["mail_searchable"] is False
    assert items[n]["next_step"] == "Hämtas inte ur mejlen: underlaget är lönespecifikationen, skattekontot eller kontoutdraget."


async def test_sends_no_mail_search_for_an_imported_verifikat_it_points_at_the_waiver(
  session: AsyncSession, company: UUID, user: User, sources: Sources
) -> None:
  # crm#1582: ~180 SIE-imported purchases whose underlag the former byrå kept on paper were sent to a mail search that could
  # never find them.
  items = await worklist(
    session,
    company,
    user,
    sources,
    [
      {**rpc_row(41, "Kortköp Clas Ohlson", 900), "source_type": "import"},
      {**rpc_row(42, "Hetzner Online GmbH", 600), "source_type": "import"},
      {**rpc_row(43, "Lön augusti", 30000), "source_type": "import"},
      rpc_row(44, "Hetzner Online GmbH", 600),
    ],
    [
      *[(41, "1930", 0, 900), (41, "5410", 720, 0), (41, "2641", 180, 0)],
      *[(42, "1930", 0, 600), (42, "6540", 600, 0)],
      *[(43, "1930", 0, 30000), (43, "7210", 30000, 0)],
      *[(44, "1930", 0, 600), (44, "6540", 600, 0)],
    ],
  )
  for n in (41, 42, 43):
    assert (items[n]["mail_searchable"], items[n]["portal"], items[n]["underlag_on"]) == (False, None, None)
    assert f'"{UNDERLAG_ARCHIVED_ELSEWHERE_REASON}"' in items[n]["next_step"]
  # The same purchase booked in the app is still worth a mail search.
  assert items[44]["mail_searchable"] is True


async def test_counts_a_refund_and_a_verifikat_that_debits_only_input_vat_as_purchases(
  session: AsyncSession, company: UUID, user: User, sources: Sources
) -> None:
  items = await worklist(
    session,
    company,
    user,
    sources,
    [
      # Money in, but a cost is credited: the vendor's credit note is the underlag.
      rpc_row(31, "BOOKING.COM · Återbetalning avbokat hotell", 1120),
      # A ledger mirrored from another system books the purchase's VAT and nothing else.
      rpc_row(32, "PAYPAL *MICROSOFT,4029357733,IE · spegling av annan kontering", 2400),
    ],
    [
      *[(31, "1930", 1120, 0), (31, "5890", 0, 1000), (31, "2641", 0, 120)],
      *[(32, "1935", 0, 2400), (32, "2641", 2400, 0)],
    ],
  )
  assert items[31]["mail_searchable"] is True
  assert items[32]["mail_searchable"] is True
  portal = items[32]["portal"]
  assert portal is not None
  assert portal["vendor"] == "Microsoft 365"


async def test_hands_over_the_invoice_already_on_the_verifikat_a_payment_names_instead_of_a_mail_search(
  session: AsyncSession, company: UUID, user: User, sources: Sources
) -> None:
  # crm#1584: a migrated payment names its invoice verifikat only in the text, and the invoice PDF is already on it.
  sources.transactions = []
  payment = {
    **rpc_row(27, "Leverantörsfaktura #1001 betald till Konsultbolaget AB (V299)", 45475),
    "voucher_series": "V",
    "entry_date": "2026-01-26",
    "source_type": "import",
  }
  sources.rpc = {"ok": True, "total_count": 1, "verifikat": [payment]}
  await insert_row(
    session,
    "journal_entries",
    id=UUID(je(299)),
    user_id=user.id,
    company_id=company,
    fiscal_period_id=uuid4(),
    entry_date=date(2025, 12, 28),
    description="Leverantörsfaktura",
    source_type="import",
    status="posted",
    voucher_series="V",
    voucher_number=299,
    source_voucher_series="V",
    source_voucher_number=299,
  )
  await insert_lines(session, [(27, "2440", 45475, 0), (27, "1932", 0, 45475), (299, "2440", 0, 45475), (299, "6550", 45475, 0)])
  async with replica(session):
    document = await insert_document(session, company, user.id, journal_entry_id=UUID(je(299)))

  [item] = (await resolve_agent_worklist(session, company))["items"]

  assert (item["journal_entry_id"], item["mail_searchable"], item["portal"]) == (je(27), False, None)
  assert item["next_step"] == "Fakturan finns redan på V299 (2025-12-28): koppla en kopia av den till det här verifikatet."
  assert item["underlag_on"] == {"voucher": "V299", "journal_entry_id": je(299), "entry_date": "2025-12-28", "document_id": str(document)}


async def test_next_step_kind_reads_source_type_import_before_any_word_or_line() -> None:
  assert next_step_kind("ICA Kvantum Solna", [], None, "import") == "imported"
  assert next_step_kind("Skatteverket skattekonto", [], [{"account_number": "1630", "debit_amount": 100}], "import") == "imported"
  assert next_step_kind("ICA Kvantum Solna", [], None, "bank_transaction") == "kivra"
  assert next_step_kind("ICA Kvantum Solna") == "kivra"


async def test_names_the_same_reason_the_waiver_dialogs_suggest_so_the_two_cannot_drift_apart() -> None:
  sv = next(p for p in (parent / "apps/web/src/messages/sv.json" for parent in Path(__file__).resolve().parents) if p.exists())
  messages = json.loads(sv.read_text(encoding="utf-8"))
  assert messages["journal_list"]["no_doc_required_suggestion_archived_elsewhere"] == UNDERLAG_ARCHIVED_ELSEWHERE_REASON
