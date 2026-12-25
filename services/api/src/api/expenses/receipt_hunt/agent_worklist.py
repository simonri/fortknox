"""Kvittojakten for a connected agent: port of src/lib/receipt-hunt/agent-worklist.ts.

What is missing an underlag, shaped so an agent with its own mail connector can go and find it. The built-in hunt
(hunt.py) searches the mailbox the app is connected to; this is the other engine for the same job: the user's own
agent searches through ITS mail connector, and this module only tells it what to look for. Nothing here reads mail or
writes anything.

Two sources, one list:
 - posted verifikat without underlag (the verifikat_without_documents RPC, the same truth as the Att göra row),
   enriched with the supplier invoice or bank transaction behind the verifikat so there is a name to search on;
 - unbooked purchases without a receipt: every outflow the Underlag page lists (purchases_without_underlag), whatever its
   amount or currency, so the agent and the page never disagree about what is missing. Not the built-in hunt's
   candidates, whose 100 kr floor is a cost bound on its own mail search and model call (crm#1785).

A supplier invoice without a document is not a third source: it surfaces as its registration verifikat, which is
where its underlag has to land.
"""

import datetime as dt
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, NotRequired, TypedDict

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import service as bookkeeping
from api.bookkeeping.entry_lines import fetch_lines_by_entry_ids
from api.bookkeeping.rows import pg_row
from api.bookkeeping.voucher_plausibility import books_purchase, moves_only_between_own_accounts
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.js_json import utf16_sort_key
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.companies.branding_config import get_branding
from api.documents.inbox_address import resolve_inbox_address
from api.expenses.receipt_hunt.company_portals import CompanyPortal, resolve_portal
from api.expenses.receipt_hunt.company_portals_read import read_company_portals
from api.expenses.receipt_hunt.select import FETCH_DATE_WINDOW_DAYS, can_have_email_receipt
from api.expenses.receipt_hunt.underlag_elsewhere import UnderlagElsewhere, resolve_underlag_elsewhere
from api.money import to_double
from api.transactions import purchases_without_underlag

type AgentWorklistKind = Literal["verifikat", "transaction"]
type NextStepKind = Literal["imported", "not_mail", "no_purchase", "stripe", "own_transfer", "portal", "kivra", "paper", "mail"]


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
  # False for rows that never have a mailed receipt (salary, tax, bank fees, Stripe's rows), for verifikat that bought
  # nothing (money in, a share issue) and for verifikat imported from earlier books: the agent skips the mail search and
  # reports them as needing a human. A transfer between the company's own accounts is not on the list at all: the bank
  # statement is its underlag.
  mail_searchable: bool
  portal: PortalHint | None  # where the invoice lives when the vendor does not mail it
  # The card charge may exceed the receipt total: a restaurant bill is signed for with a tip the printed kvitto never
  # shows, and an agent comparing amounts strictly calls that a mismatch.
  tip_possible: bool
  # One sentence in Swedish, naming one place and one action, for the human who has to fetch this underlag
  # themselves. It says where the receipt is, never what was tried.
  next_step: str
  # Set when the verifikat pays an invoice whose underlag is already on the invoice's own verifikat: stage `document_id`
  # on this one with copy: true instead of searching mail (crm#1584). None otherwise, and always for a transaction.
  underlag_on: UnderlagElsewhere | None


class AgentWorklist(TypedDict):
  items: list[AgentWorklistItem]
  total_count: int
  inbox_address: str | None  # mail forwarded here becomes an inbox document; None when not provisioned
  next_offset: NotRequired[int]  # pass as `offset` for the next page; absent on the last page


# Verifikat already carrying a staged or settled link are not asked about twice.
CLAIMED_STATUSES = ("pending", "committing", "committed")
LINK_OPERATION_TYPES = ("link_document_to_voucher", "link_documents_to_vouchers", "attach_document_to_transaction")
LOOKUP_CHUNK = 150
MAX_ITEMS = 100
# verifikat_without_documents returns at most this many rows per call.
VERIFIKAT_PAGE = 100
# How many verifikat (most recent first) the list is ranked over. Fixed, never derived from `offset`: a window that grew
# with the page would re-rank, and page two would repeat or skip items of page one. Also the most verifikat the VAT close
# check classifies (api.common.composition.missing_underlag_errands).
VERIFIKAT_WINDOW = 500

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

# A payment provider's own rows on its statement, which bought nothing: Wise books its charge for a card payment, transfer
# or conversion as a row of its own, and a move between the company's currency balances as another. Read on the bank row's
# own description: a fee on a transfer carries the payee of the transfer as its merchant name.
_PROVIDER_OWN_ROW = js_re(r"^(?:FEE-(?:CARD|TRANSFER|BALANCE)-\d+|BALANCE-\d+\s+Converted\b)", "i")

# transactions.import_source of the Stripe feed, which brings the Stripe balance in as a bank account. Every outflow on it is
# Stripe's own row (a fee, automatic tax, a refund, a payout): no mailbox holds a receipt for one. Read on the row's source,
# never its words: a card purchase paid through Stripe at another merchant on the bank account has a receipt of its own.
STRIPE_FEED_IMPORT_SOURCE = "stripe"

# The "Inget underlag krävs" reason for an imported verifikat whose underlag stays where the earlier books were kept. BFL 7
# kap asks that the underlag is kept, readable and producible for seven years, not that it moves into the system the books
# moved to. The waiver dialogs suggest the same text (journal_list.no_doc_required_suggestion_archived_elsewhere).
UNDERLAG_ARCHIVED_ELSEWHERE_REASON = "Underlag arkiverat utanför Fortknox (tidigare system eller papper)"


def _shift_date(iso_date: str, days: int) -> str:
  return (dt.date.fromisoformat(iso_date) + dt.timedelta(days=days)).isoformat()


def next_step_kind(
  descriptor: str | None,
  company_portals: Sequence[CompanyPortal] = (),
  lines: Sequence[Mapping[str, Any]] | None = None,
  source_type: str | None = None,
  import_source: str | None = None,
) -> NextStepKind:
  """Which errand a missing underlag actually needs, from its descriptor and, for a posted verifikat, the accounts it books
  on. Derived, never stored, so the app can classify the rows it already has without an agent having run.

  Ordered by how a receipt reaches a Swedish company: a vendor that withholds its invoice behind a login, a chain that sends
  to Kivra, a counter purchase that only exists on paper, otherwise the mailbox. Before them, what has no receipt: salary
  and tax, and a verifikat that bought nothing. Before those, a row of the Stripe feed (or a verifikat booked from one) and
  a transfer between the company's own accounts, read before the words, whatever it is called. First of all a verifikat
  imported from earlier books (source_type 'import'): its underlag is where those books were kept (crm#1582).

  `lines` are a posted verifikat's, None for an unbooked bank row, which has only its words."""
  if source_type == "import":
    return "imported"
  if import_source == STRIPE_FEED_IMPORT_SOURCE:
    return "stripe"
  if lines is not None and moves_only_between_own_accounts(lines):
    return "own_transfer"
  if not can_have_email_receipt(descriptor):
    return "not_mail"
  if lines is not None and not books_purchase(lines):
    return "no_purchase"
  if resolve_portal(company_portals, descriptor):
    return "portal"
  text_ = descriptor or ""
  if _KIVRA_DESCRIPTOR.search(text_):
    return "kivra"
  if _TIP_DESCRIPTOR.search(text_) or _IN_PERSON_DESCRIPTOR.search(text_):
    return "paper"
  return "mail"


def _next_step(kind: NextStepKind, portal: PortalHint | None) -> str:
  """One sentence, one place, one action. Never mentions searching, agents or what failed."""
  match kind:
    case "imported":
      return (
        "Importerat verifikat: underlaget finns där bokföringen fördes tidigare. Ligger det kvar där, markera det Inget underlag krävs med"
        + f' orsaken "{UNDERLAG_ARCHIVED_ELSEWHERE_REASON}".'
      )
    case "own_transfer":
      return "Överföring mellan egna konton: kontoutdraget är underlaget, så det finns inget att hämta."
    case "not_mail":
      return "Hämtas inte ur mejlen: underlaget är lönespecifikationen, skattekontot eller kontoutdraget."
    case "no_purchase":
      return "Inget inköp, så inget kvitto: underlaget är kontoutdraget eller betalleverantörens rapport."
    case "stripe":
      return "Logga in på Stripe och ladda ner underlaget: månadsfakturan för Stripes avgifter, saldorapporten för övriga rader."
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


def _with_search_hints(
  base: dict[str, Any],
  company_portals: Sequence[CompanyPortal],
  lines: Sequence[Mapping[str, Any]] | None = None,
  underlag_on: UnderlagElsewhere | None = None,
  source_type: str | None = None,
  import_source: str | None = None,
) -> AgentWorklistItem:
  descriptor = base["counterparty"] if base["counterparty"] is not None else base["description"]
  # A payment that settles an invoice opens the window earlier: the invoice was mailed when it was issued, the payment
  # happens on the due date. The window never closes later, because a document dated well after the charge belongs to
  # the next period, not this purchase.
  settles_invoice = bool(base["invoice_number"]) or _INVOICE_DESCRIPTOR.search(descriptor or "") is not None
  search_from = _shift_date(base["date"], -(INVOICE_DAYS_BEFORE if settles_invoice else FETCH_DATE_WINDOW_DAYS))
  search_to = _shift_date(base["date"], FETCH_DATE_WINDOW_DAYS)
  # The invoice is already in the books: the errand is a copy, not a search.
  if underlag_on is not None:
    return {
      **base,  # type: ignore[typeddict-item]
      "search_from": search_from,
      "search_to": search_to,
      "mail_searchable": False,
      "portal": None,
      "tip_possible": False,
      "next_step": f"Fakturan finns redan på {underlag_on['voucher']} ({underlag_on['entry_date']}): koppla en kopia av den till det här verifikatet.",
      "underlag_on": underlag_on,
    }
  # An unbooked bank row has no lines to say it bought nothing, only its words and the feed it came from.
  provider_own_row = (
    base["kind"] == "transaction" and import_source != STRIPE_FEED_IMPORT_SOURCE and _PROVIDER_OWN_ROW.search(base["description"] or "") is not None
  )
  kind: NextStepKind = "no_purchase" if provider_own_row else next_step_kind(descriptor, company_portals, lines, source_type, import_source)
  mail_searchable = kind not in ("imported", "not_mail", "no_purchase", "stripe", "own_transfer")
  # The company's own portal for the supplier first, then the directory's.
  portal = resolve_portal(company_portals, descriptor) if mail_searchable else None
  portal_hint: PortalHint | None = {"vendor": portal["vendor"], "url": portal["url"], "note": portal["note"]} if portal else None
  return {
    **base,  # type: ignore[typeddict-item]
    "search_from": search_from,
    "search_to": search_to,
    "mail_searchable": mail_searchable,
    "portal": portal_hint,
    "tip_possible": _TIP_DESCRIPTOR.search(descriptor or "") is not None,
    "next_step": _next_step(kind, portal_hint),
    "underlag_on": None,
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


async def _fetch_verifikat_context(session: AsyncSession, company_id: Any, journal_entry_ids: list[str]) -> tuple[dict[str, dict[str, Any]], set[str]]:
  """Who the verifikat is about: the supplier invoice it registers, else the bank row it books. Beside it, which verifikat
  have a row of the Stripe feed booked on them: through the row's own pointer, or through a voucher link, the only anchor of
  a samlingsverifikat's rows."""
  context: dict[str, dict[str, Any]] = {}
  stripe_fed: set[str] = set()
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
          SELECT journal_entry_id::text AS journal_entry_id, merchant_name, amount, currency, import_source
            FROM transactions WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
        """),
        params,
      )
    ).mappings()
    stripe_links = await session.execute(
      text("""
        SELECT l.journal_entry_id::text FROM transaction_voucher_links l JOIN transactions t ON t.id = l.transaction_id
         WHERE l.company_id = CAST(:c AS uuid) AND t.import_source = :source AND l.journal_entry_id = ANY(CAST(:ids AS uuid[]))
      """),
      {**params, "source": STRIPE_FEED_IMPORT_SOURCE},
    )
    stripe_fed.update(stripe_links.scalars())
    # Bank rows first so a supplier invoice, which names the supplier and the invoice number, overwrites the thinner
    # bank descriptor.
    for r in (pg_row(row) for row in transactions):
      if r["import_source"] == STRIPE_FEED_IMPORT_SOURCE:
        stripe_fed.add(r["journal_entry_id"])
      context[r["journal_entry_id"]] = {"counterparty": r["merchant_name"], "invoice_number": None, "amount": abs(r["amount"]), "currency": r["currency"]}
    for r in si_rows:
      context[r["registration_journal_entry_id"]] = {
        "counterparty": r["supplier_name"],
        "invoice_number": r["supplier_invoice_number"],
        "amount": r["total"],
        "currency": r["currency"],
      }
  return context, stripe_fed


class _VerifikatFacts(TypedDict):
  context: dict[str, dict[str, Any]]
  lines: dict[str, list[dict[str, Any]]]
  feed_of: Callable[[str], str | None]  # the feed (import_source) to read each verifikat's errand on: the Stripe feed's, or None


async def _fetch_verifikat_facts(session: AsyncSession, company_id: Any, journal_entry_ids: list[str]) -> _VerifikatFacts:
  """Who each verifikat is about and what it booked: what its errand is read on."""
  context, stripe_fed = await _fetch_verifikat_context(session, company_id, journal_entry_ids)
  # What each verifikat booked: whether it bought anything at all, and whether it pays an invoice. A verifikat without any
  # line has no entry, so it is read on its words alone.
  lines: dict[str, list[dict[str, Any]]] = {}
  for line in await fetch_lines_by_entry_ids(session, journal_entry_ids, "account_number, debit_amount, credit_amount"):
    lines.setdefault(line["journal_entry_id"], []).append(line)
  return {"context": context, "lines": lines, "feed_of": lambda entry_id: STRIPE_FEED_IMPORT_SOURCE if entry_id in stripe_fed else None}


def _verifikat_kind(facts: _VerifikatFacts, company_portals: Sequence[CompanyPortal], row: Mapping[str, Any]) -> NextStepKind:
  entry_id = row["journal_entry_id"]
  counterparty = (facts["context"].get(entry_id) or {}).get("counterparty")
  descriptor = counterparty if counterparty is not None else row["description"]
  return next_step_kind(descriptor, company_portals, facts["lines"].get(entry_id), row.get("source_type"), facts["feed_of"](entry_id))


async def verifikat_next_step_kinds(session: AsyncSession, company_id: Any, rows: Sequence[Mapping[str, Any]]) -> dict[str, NextStepKind]:
  """The errand (next_step_kind) of each verifikat without underlag, read on what the worklist reads a verifikat on. For
  readers that hold verifikat_without_documents' rows ({journal_entry_id, description, source_type}) rather than the
  worklist (the missing-underlag list, the VAT close check), so one verifikat reads as the same errand everywhere. Raises on
  a failed read."""
  if not rows:
    return {}
  facts = await _fetch_verifikat_facts(session, company_id, list(dict.fromkeys(row["journal_entry_id"] for row in rows)))
  company_portals = await read_company_portals(session, company_id)
  return {row["journal_entry_id"]: _verifikat_kind(facts, company_portals, row) for row in rows}


async def _fetch_verifikat_window(session: AsyncSession, company_id: Any, since: str | None, until: str | None) -> tuple[list[dict[str, Any]], int]:
  """The ranking window of verifikat without underlag, paged through verifikat_without_documents' own cap."""
  rows: list[dict[str, Any]] = []
  total = 0
  for offset in range(0, VERIFIKAT_WINDOW, VERIFIKAT_PAGE):
    result = await bookkeeping.verifikat_without_documents(session, company_id, since, 0, VERIFIKAT_PAGE, offset, until)
    if not (result or {}).get("ok"):
      code = (result or {}).get("code")
      raise RuntimeError(f"verifikat_without_documents failed: {code if code is not None else 'unknown error'}")
    total = result.get("total_count") or 0
    page = result.get("verifikat") or []
    rows.extend(page)
    if len(page) < VERIFIKAT_PAGE or len(rows) >= total:
      break
  return rows, total


def _kind_rank(kind: str) -> int:
  return 0 if kind == "transaction" else 1


async def resolve_agent_worklist(
  session: AsyncSession, company_id: Any, *, limit: int | None = None, offset: int | None = None, since: str | None = None, until: str | None = None
) -> AgentWorklist:
  """The agent's worklist: unbooked bank purchases first, then posted verifikat, largest amount first within each. A
  receipt found before booking lets the purchase be booked from it; a posted verifikat only gains a link. Within a
  kind the biggest gaps in the räkenskapsinformation are worth a mail search first. `since` and `until` are ISO dates, both
  inclusive, applied to both sources."""
  limit = min(max(1, 25 if limit is None else limit), MAX_ITEMS)
  offset = max(0, offset or 0)

  window, window_total = await _fetch_verifikat_window(session, company_id, since, until)
  transactions = await purchases_without_underlag.fetch_purchases_without_underlag(session, company_id)
  claimed_journal_entries, claimed_transactions = await _fetch_claimed_targets(session, company_id)
  inbox_address = await resolve_inbox_address(session, company_id)
  company_portals = await read_company_portals(session, company_id)

  unclaimed = [v for v in window if v["journal_entry_id"] not in claimed_journal_entries]
  facts = await _fetch_verifikat_facts(session, company_id, [v["journal_entry_id"] for v in unclaimed])
  # A transfer between the company's own accounts has the bank statement as its underlag: nothing is missing and there is
  # nothing to hunt for, so it is left out like a claimed one.
  verifikat = [v for v in unclaimed if _verifikat_kind(facts, company_portals, v) != "own_transfer"]
  underlag_elsewhere = await resolve_underlag_elsewhere(session, company_id, verifikat, facts["lines"])

  # Ranked on the SEK value: `amount` is in the row's own currency, and a USD 90 subscription must not sort under a
  # 100 kr parking receipt.
  ranked: list[tuple[float, AgentWorklistItem]] = []
  for v in verifikat:
    entry_id = v["journal_entry_id"]
    ctx = facts["context"].get(entry_id)
    gross = to_double(v["gross_amount"])
    ranked.append(
      (
        gross,
        _with_search_hints(
          {
            "kind": "verifikat",
            "journal_entry_id": entry_id,
            "transaction_id": None,
            "voucher": format_voucher(v) if v["voucher_series"] else str(v["voucher_number"]),
            "date": v["entry_date"],
            "amount": ctx["amount"] if ctx is not None and ctx["amount"] is not None else gross,
            "currency": ctx["currency"] if ctx is not None and ctx["currency"] is not None else "SEK",
            "counterparty": ctx["counterparty"] if ctx is not None else None,
            "description": v["description"],
            "invoice_number": ctx["invoice_number"] if ctx is not None else None,
          },
          company_portals,
          facts["lines"].get(entry_id),
          underlag_elsewhere.get(entry_id),
          v.get("source_type"),
          facts["feed_of"](entry_id),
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
    if until and utf16_sort_key(tx["date"]) > utf16_sort_key(until):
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
          },
          company_portals,
          import_source=tx.get("import_source"),
        ),
      )
    )

  ranked.sort(key=lambda r: (_kind_rank(r[1]["kind"]), -r[0]))
  end = offset + limit
  worklist: AgentWorklist = {
    "items": [item for _, item in ranked[offset:end]],
    # The verifikat total may exceed the window fetched here; claimed rows and transfers between own accounts inside the
    # window are subtracted so the number matches what the agent can actually work on.
    "total_count": window_total - (len(window) - len(verifikat)) + sum(1 for _, item in ranked if item["kind"] == "transaction"),
    "inbox_address": inbox_address,
  }
  if end < len(ranked):
    worklist["next_offset"] = end
  return worklist
