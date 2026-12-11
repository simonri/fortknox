"""Kvittojakten for a connected agent: port of src/lib/receipt-hunt/agent-worklist.ts (purchasing.api.04).

What is missing an underlag, shaped so an agent with its own mail connector can go and find it. The built-in hunt
(hunt.py) searches the mailbox the app is connected to; this is the other engine for the same job: the user's own
agent searches through ITS mail connector, and this module only tells it what to look for. Nothing here reads mail or
writes anything.

Two sources, one list:
 - posted verifikat without underlag (the verifikat_without_documents RPC, the same truth as the Att göra row),
   enriched with the supplier invoice or bank transaction behind the verifikat so there is a name to search on;
 - unbooked purchases without a receipt (the built-in hunt's own candidate predicate, so the two engines never
   disagree about what is missing).

A supplier invoice without a document is not a third source: it surfaces as its registration verifikat, which is
where its underlag has to land.
"""

import datetime as dt
from collections.abc import Mapping
from typing import Any, Literal, TypedDict

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import service as bookkeeping
from api.bookkeeping.rows import pg_row
from api.common.js_json import utf16_sort_key
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.companies.branding_config import get_branding
from api.expenses.receipt_hunt import hunt
from api.expenses.receipt_hunt.portal_directory import lookup_portal
from api.expenses.receipt_hunt.select import FETCH_DATE_WINDOW_DAYS, can_have_email_receipt
from api.money import to_double
from api.settings import settings

type AgentWorklistKind = Literal["verifikat", "transaction"]
type NextStepKind = Literal["not_mail", "portal", "kivra", "paper", "mail"]


class PortalHint(TypedDict):
  vendor: str
  url: str
  note: str | None


class AgentWorklistItem(TypedDict):
  kind: AgentWorklistKind
  journal_entry_id: str | None  # kind 'verifikat': the target of gnubok_link_document_to_voucher
  transaction_id: str | None  # kind 'transaction': the target of gnubok_attach_document_to_transaction
  voucher: str | None  # "A217" for a verifikat, None for an unbooked transaction
  date: str
  amount: float  # positive, in `currency`
  currency: str
  counterparty: str | None  # best available name to search mail for; None when only `description` exists
  description: str | None
  invoice_number: str | None  # the supplier's own invoice number when the verifikat registers a supplier invoice
  search_from: str  # mail is worth searching from `search_from` to `search_to` (inclusive)
  search_to: str
  # False for rows that never have a mailed receipt (salary, tax, bank fees): the agent skips the mail search and
  # reports them as needing a human.
  mail_searchable: bool
  portal: PortalHint | None  # where the invoice lives when the vendor does not mail it
  # The card charge may exceed the receipt total: a restaurant bill is signed for with a tip the printed kvitto never
  # shows, and an agent comparing amounts strictly calls that a mismatch.
  tip_possible: bool
  # One sentence in Swedish, naming one place and one action, for the human who has to fetch this underlag
  # themselves. It says where the receipt is, never what was tried.
  next_step: str


class AgentWorklist(TypedDict):
  items: list[AgentWorklistItem]
  total_count: int
  inbox_address: str | None  # mail forwarded here becomes an inbox document; None when not provisioned


# Verifikat already carrying a staged or settled link are not asked about twice.
CLAIMED_STATUSES = ("pending", "committing", "committed")
LINK_OPERATION_TYPES = ("link_document_to_voucher", "link_documents_to_vouchers", "attach_document_to_transaction")
LOOKUP_CHUNK = 150
MAX_ITEMS = 100

# How far back an invoice settled by bankgiro, plusgiro or OCR is worth searching for. The payment happens on the due
# date; the invoice that backs it was mailed when it was issued, a month or more earlier, so the symmetric ±10-day
# window around the payment misses it entirely.
INVOICE_DAYS_BEFORE = 45

# A payment that settles an invoice rather than buying something on the spot.
_INVOICE_DESCRIPTOR = js_re(r"bankgiro|plusgiro|\bbg\b|\bpg\b|\bocr\b|faktura|invoice", "i")
# Places where the card charge is the bill plus a tip.
_TIP_DESCRIPTOR = js_re(r"restaurang|restaurant|\brest\b|bistro|brasserie|pizzeria|sushi|kebab|krog|\bbar\b|cafe|café|\bkafe\b|deli|matsal", "i")
# Chains that send their receipt to Kivra instead of mailing it: a mail search for these is wasted.
_KIVRA_DESCRIPTOR = js_re(r"\bica\b|\bcoop\b|apotek|\bjula\b|kjell|rusta|stadium|åhléns|ahlens|systembolaget|willys|hemköp|clas ohlson", "i")
# Bought in person, so the receipt is usually paper or in the vendor's app.
_IN_PERSON_DESCRIPTOR = js_re(
  r"parkering|easypark|parkster|circle k|preem|okq8|\bshell\b|\bst1\b|\btaxi\b|uber|pressbyrån|7-eleven|zettle|izettle",
  "i",
)


def _shift_date(iso_date: str, days: int) -> str:
  return (dt.date.fromisoformat(iso_date) + dt.timedelta(days=days)).isoformat()


def next_step_kind(descriptor: str | None) -> NextStepKind:
  """Which errand a missing underlag actually needs, from its descriptor alone: a vendor that withholds its invoice
  behind a login, a chain that sends to Kivra, a counter purchase that only exists on paper, otherwise the mailbox.
  Derived, never stored, so the app can classify the rows it already has without an agent having run."""
  if not can_have_email_receipt(descriptor):
    return "not_mail"
  if lookup_portal(descriptor):
    return "portal"
  text_ = descriptor or ""
  if _KIVRA_DESCRIPTOR.search(text_):
    return "kivra"
  if _TIP_DESCRIPTOR.search(text_) or _IN_PERSON_DESCRIPTOR.search(text_):
    return "paper"
  return "mail"


def _next_step(descriptor: str | None, portal: PortalHint | None) -> str:
  """One sentence, one place, one action. Never mentions searching, agents or what failed."""
  match next_step_kind(descriptor):
    case "not_mail":
      return "Hämtas inte ur mejlen: underlaget är lönespecifikationen, skattekontot eller kontoutdraget."
    case "portal":
      vendor = portal["vendor"] if portal is not None else "leverantören"
      url = portal["url"] if portal is not None else ""
      return js_trim(f"Logga in på {vendor} och ladda ner fakturan: {url}")
    case "kivra":
      # The TS named Accounted; the share target is this app, so the sentence names the configured branding.
      return f"Kvittot ligger troligen i Kivra: öppna det, tryck Dela och välj {get_branding().app_name}."
    case "paper":
      return "Papperskvitto: fota det med mobilen och skicka det till kvittoadressen."
    case "mail":
      return "Leta i mejlen och vidarebefordra kvittot till kvittoadressen."


def _with_search_hints(base: dict[str, Any]) -> AgentWorklistItem:
  descriptor = base["counterparty"] if base["counterparty"] is not None else base["description"]
  portal = lookup_portal(descriptor)
  # A payment that settles an invoice opens the window earlier: the invoice was mailed when it was issued, the payment
  # happens on the due date. The window never closes later, because a document dated well after the charge belongs to
  # the next period, not this purchase.
  settles_invoice = bool(base["invoice_number"]) or _INVOICE_DESCRIPTOR.search(descriptor or "") is not None
  portal_hint: PortalHint | None = {"vendor": portal.vendor, "url": portal.url, "note": portal.note} if portal else None
  return {
    **base,  # type: ignore[typeddict-item]
    "search_from": _shift_date(base["date"], -(INVOICE_DAYS_BEFORE if settles_invoice else FETCH_DATE_WINDOW_DAYS)),
    "search_to": _shift_date(base["date"], FETCH_DATE_WINDOW_DAYS),
    "mail_searchable": can_have_email_receipt(descriptor),
    "portal": portal_hint,
    "tip_possible": _TIP_DESCRIPTOR.search(descriptor or "") is not None,
    "next_step": _next_step(descriptor, portal_hint),
  }


async def _fetch_claimed_targets(session: AsyncSession, company_id: Any) -> tuple[set[str], set[str]]:
  rows = await session.execute(
    text("""
      SELECT params FROM pending_operations
       WHERE company_id = CAST(:c AS uuid) AND operation_type = ANY(:types) AND status = ANY(:statuses)
       ORDER BY id ASC
    """),
    {"c": str(company_id), "types": list(LINK_OPERATION_TYPES), "statuses": list(CLAIMED_STATUSES)},
  )
  journal_entry_ids: set[str] = set()
  transaction_ids: set[str] = set()
  for (params,) in rows:
    p: Mapping[str, Any] = params or {}
    if isinstance(p.get("journal_entry_id"), str) and p["journal_entry_id"]:
      journal_entry_ids.add(p["journal_entry_id"])
    if isinstance(p.get("transaction_id"), str) and p["transaction_id"]:
      transaction_ids.add(p["transaction_id"])
    # link_documents_to_vouchers: N links staged as one operation.
    for link in p.get("links") or []:
      if isinstance(link.get("journal_entry_id"), str) and link["journal_entry_id"]:
        journal_entry_ids.add(link["journal_entry_id"])
  return journal_entry_ids, transaction_ids


async def _fetch_inbox_address(session: AsyncSession, company_id: Any) -> str | None:
  domain = settings.MAIL_INBOUND_DOMAIN
  if not domain:
    return None
  rows = (
    await session.execute(
      text("SELECT local_part FROM company_inboxes WHERE company_id = CAST(:c AS uuid) AND status = 'active' LIMIT 2"), {"c": str(company_id)}
    )
  ).all()
  # maybeSingle(): no row is null, and so is the error several rows raise.
  if len(rows) != 1:
    return None
  return f"{rows[0][0]}@{domain}"


async def _fetch_verifikat_context(session: AsyncSession, company_id: Any, journal_entry_ids: list[str]) -> dict[str, dict[str, Any]]:
  """Who the verifikat is about: the supplier invoice it registers, else the bank row it books."""
  context: dict[str, dict[str, Any]] = {}
  for i in range(0, len(journal_entry_ids), LOOKUP_CHUNK):
    chunk = journal_entry_ids[i : i + LOOKUP_CHUNK]
    params = {"c": str(company_id), "ids": chunk}
    supplier_invoices = (
      await session.execute(
        text("""
          SELECT si.registration_journal_entry_id::text AS registration_journal_entry_id, si.supplier_invoice_number, si.total, si.currency,
                 s.name AS supplier_name
            FROM supplier_invoices si LEFT JOIN suppliers s ON s.id = si.supplier_id
           WHERE si.company_id = CAST(:c AS uuid) AND si.registration_journal_entry_id = ANY(CAST(:ids AS uuid[]))
        """),
        params,
      )
    ).mappings()
    si_rows = [pg_row(r) for r in supplier_invoices]
    transactions = (
      await session.execute(
        text("""
          SELECT journal_entry_id::text AS journal_entry_id, merchant_name, amount, currency
            FROM transactions WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
        """),
        params,
      )
    ).mappings()
    # Bank rows first so a supplier invoice, which names the supplier and the invoice number, overwrites the thinner
    # bank descriptor.
    for r in (pg_row(row) for row in transactions):
      context[r["journal_entry_id"]] = {"counterparty": r["merchant_name"], "invoice_number": None, "amount": abs(r["amount"]), "currency": r["currency"]}
    for r in si_rows:
      context[r["registration_journal_entry_id"]] = {
        "counterparty": r["supplier_name"],
        "invoice_number": r["supplier_invoice_number"],
        "amount": r["total"],
        "currency": r["currency"],
      }
  return context


def _kind_rank(kind: str) -> int:
  return 0 if kind == "transaction" else 1


async def resolve_agent_worklist(session: AsyncSession, company_id: Any, *, limit: int | None = None, since: str | None = None) -> AgentWorklist:
  """The agent's worklist: unbooked bank purchases first, then posted verifikat, largest amount first within each. A
  receipt found before booking lets the purchase be booked from it; a posted verifikat only gains a link. Within a
  kind the biggest gaps in the räkenskapsinformation are worth a mail search first."""
  limit = min(max(1, 25 if limit is None else limit), MAX_ITEMS)

  verifikat_result = await bookkeeping.verifikat_without_documents(session, company_id, since, 0, MAX_ITEMS, 0)
  transactions = await hunt.fetch_candidate_transactions(session, str(company_id))
  claimed_journal_entries, claimed_transactions = await _fetch_claimed_targets(session, company_id)
  inbox_address = await _fetch_inbox_address(session, company_id)
  if not (verifikat_result or {}).get("ok"):
    code = (verifikat_result or {}).get("code")
    raise RuntimeError(f"verifikat_without_documents failed: {code if code is not None else 'unknown error'}")

  every_verifikat = verifikat_result.get("verifikat") or []
  verifikat = [v for v in every_verifikat if v["journal_entry_id"] not in claimed_journal_entries]
  context = await _fetch_verifikat_context(session, company_id, [v["journal_entry_id"] for v in verifikat])

  # Ranked on the SEK value: `amount` is in the row's own currency, and a USD 90 subscription must not sort under a
  # 100 kr parking receipt.
  ranked: list[tuple[float, AgentWorklistItem]] = []
  for v in verifikat:
    ctx = context.get(v["journal_entry_id"])
    gross = to_double(v["gross_amount"])
    ranked.append(
      (
        gross,
        _with_search_hints(
          {
            "kind": "verifikat",
            "journal_entry_id": v["journal_entry_id"],
            "transaction_id": None,
            "voucher": f"{v['voucher_series']}{v['voucher_number']}" if v["voucher_series"] else str(v["voucher_number"]),
            "date": v["entry_date"],
            "amount": ctx["amount"] if ctx is not None and ctx["amount"] is not None else gross,
            "currency": ctx["currency"] if ctx is not None and ctx["currency"] is not None else "SEK",
            "counterparty": ctx["counterparty"] if ctx is not None else None,
            "description": v["description"],
            "invoice_number": ctx["invoice_number"] if ctx is not None else None,
          }
        ),
      )
    )
  for tx in transactions:
    if tx["id"] in claimed_transactions:
      continue
    if not tx["date"] or tx["amount"] is None:
      continue
    if since and utf16_sort_key(tx["date"]) < utf16_sort_key(since):
      continue
    amount_sek = tx.get("amount_sek")
    ranked.append(
      (
        abs(to_double(amount_sek if amount_sek is not None else tx["amount"])),
        _with_search_hints(
          {
            "kind": "transaction",
            "journal_entry_id": None,
            "transaction_id": tx["id"],
            "voucher": None,
            "date": tx["date"],
            "amount": abs(to_double(tx["amount"])),
            "currency": tx["currency"] if tx["currency"] is not None else "SEK",
            "counterparty": tx.get("merchant_name"),
            "description": tx.get("description"),
            "invoice_number": None,
          }
        ),
      )
    )

  ranked.sort(key=lambda r: (_kind_rank(r[1]["kind"]), -r[0]))
  total_count = verifikat_result.get("total_count")
  return {
    "items": [item for _, item in ranked[:limit]],
    # The verifikat total comes from the RPC (it may exceed the page fetched here); claimed rows inside that page are
    # subtracted so the number matches what the agent can actually work on.
    "total_count": (total_count if total_count is not None else 0)
    - (len(every_verifikat) - len(verifikat))
    + sum(1 for _, item in ranked if item["kind"] == "transaction"),
    "inbox_address": inbox_address,
  }


# Head of agent-worklist.ts not ported yet (platform.api.09 needs them for api.common.composition.missing_underlag_errands)

VERIFIKAT_WINDOW = 500
"""agent-worklist.ts VERIFIKAT_WINDOW at f55bc8614: the most verifikat one pass classifies. Value stub (RULINGS 1)."""


async def verifikat_next_step_kinds(session: AsyncSession, company_id: Any, rows: list[Mapping[str, Any]]) -> dict[str, NextStepKind]:
  """agent-worklist.ts verifikatNextStepKinds at f55bc8614. Stub (PLAN 4.10)."""
  from api.common.port_stub import PortStub

  raise PortStub("src/lib/receipt-hunt/agent-worklist.ts:verifikatNextStepKinds")
