"""Match on arrival: look in the bank for the payment of an inbox item, and record the answer on the item as a
proposal (invoice_inbox_items.bank_match_*). Never a link and never a booking: a person confirms it, through the doors
that already book an underlag against a bank row (port of src/lib/documents/bank-match/refresh.ts).

Two triggers: an item arrives with its reading, or its reading changes (refresh_inbox_item_bank_match, through
lib/operations/inbox-bank-match.ts); and bank rows arrive (transaction.synced), when the open items whose amount one
of the new rows could pay are looked at again (refresh_inbox_bank_matches_for_transactions).

A late payment (decide.py) is weighed against the other open items the row could pay, each read as it reads itself;
and once an item's answer is written, the other items whose standing proposal names a row it could claim are looked
at again, so a late claim of theirs that this item holds better is withdrawn. The answer is rewritten only when it
changes. A read failure raises: the callers are best effort and log it, since a proposal is a hint and never the item
itself.
"""

import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.common.pdf.number_text import js_date_parse_ms
from api.currency import currency_utils, riksbanken
from api.documents import inkorg_pairs, inkorg_pairs_read, repository
from api.documents.bank_match.card_token import normalise_card_last4
from api.documents.bank_match.decide import NAME_AGREEMENT, BankMatchDecision, BankMatchRival, BankMatchRules, bank_row_claims, decide_bank_match
from api.documents.bank_match.facts import BankMatchFacts, bank_match_facts, search_range
from api.documents.bank_match.known_cards import read_known_cards
from api.documents.core_receipt_matcher import CONVERTED_AMOUNT_TOLERANCE_PERCENT, calculate_merchant_similarity
from api.documents.inbox_bank_match import ProposableBankRow, bank_match_check_key, search_proposable_bank_rows
from api.documents.inbox_item_state import INBOX_ITEM_DOCUMENT_HOLD, is_open_inbox_item, with_document_hold
from api.documents.reading import load as reading_load
from api.documents.reading.load import PeppolReader
from api.documents.underlag_bank_candidates import underlag_payment_facts
from api.money import Number, to_double

type RateFor = Callable[[str, str], Awaitable[Number | None]]


@dataclass(frozen=True)
class BankMatchRefreshRules(BankMatchRules):
  """The rules, plus the reading's Peppol reader (the invoicing block's, passed in like the rest)."""

  peppol_reader: PeppolReader | None = None


@dataclass(frozen=True)
class BankMatchRefreshDeps:
  # Riksbanken's rate for a currency on a day, or None. Defaults to fetch_exchange_rate with the cache.
  rate_for: RateFor | None = None
  # Today in Stockholm, YYYY-MM-DD.
  today: str | None = None
  # After the answer is written, look again at the other open items whose standing proposal names a row this item
  # could claim (on unless False). Off for those looks themselves, which look no further, and for the bank-arrival
  # scan, which looks at every item a new row could pay.
  recheck_others: bool = True
  # The open items already read (the bank-arrival scan), so a late claim's rivals are not read again.
  open_items: Sequence[dict[str, Any]] | None = None


class OthersChecked(TypedDict):
  checked: int
  failed: int


class BankMatchRefreshOutcome(TypedDict):
  """`not_found`; `closed` (converted, booked, paired with a bank row, or moved to Arkiv: nothing to propose);
  `pending` (still being read: the reading's own arrival asks again); or `unchanged` / `updated` with the decision,
  and the other items looked at again after the write when there were any."""

  status: Literal["not_found", "closed", "pending", "unchanged", "updated"]
  decision: NotRequired[BankMatchDecision | None]
  others: NotRequired[OthersChecked]


ITEM_COLUMNS = (
  "id, status, source, document_id, extracted_data, extraction_skipped, kind_hint, channel_context, email_from, email_received_at, resend_email_id, "
  + "matched_supplier_id, matched_transaction_id, created_supplier_invoice_id, created_journal_entry_id, routed_to_arkiv_at, created_at, "
  + "bank_match_transaction_id, bank_match_basis, bank_match_evidence_level, bank_match_checked_at, bank_match_source_key"
)

# whereInboxItemOpen (inbox-item-state.ts) on the item's own columns.
_OPEN = "created_supplier_invoice_id IS NULL AND created_journal_entry_id IS NULL AND matched_transaction_id IS NULL AND routed_to_arkiv_at IS NULL"

# Open items read per bank arrival, and per late claim's rivals, newest first.
OPEN_ITEMS_SCANNED = 300
# Items looked at again per bank arrival: a first sync of 90 days must not hold the sync for minutes.
ITEMS_REFRESHED_PER_ARRIVAL = 20
# Rivals read for one item's late claims, at most. More than this many open items with the amount and no late claim is
# proposed: they cannot all be weighed, and a late claim is the one that must not take another's row.
RIVALS_READ = 10
# Other items looked at again after one item's answer is written.
OTHERS_RECHECKED = 5


def _fail(what: str, error: Mapping[str, Any]) -> RuntimeError:
  return RuntimeError(f"inbox bank match: {what} failed: {error.get('message')}")


def _str_or_none(value: object) -> str | None:
  return None if value is None else str(value)


async def _supplier_card(session: AsyncSession, company_id: Any, supplier_id: object) -> dict[str, Any] | None:
  if not supplier_id:
    return None
  read = await repository.fetch(
    session,
    "SELECT name, bankgiro, plusgiro FROM suppliers WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)",
    {"id": str(supplier_id), "c": str(company_id)},
  )
  if read.error is not None:
    raise _fail("supplier read", read.error)
  return read.first


def _card_of(extracted: object) -> str | None:
  """The card a reading says paid it (extracted_data.payment.cardLast4), or None."""
  payment = extracted.get("payment") if isinstance(extracted, dict) else None
  return normalise_card_last4(payment.get("cardLast4") if isinstance(payment, dict) else None)


async def _read_payment_card(session: AsyncSession, company_id: Any, item: dict[str, Any], kind: str) -> str | None:
  """The card number the purchase was read as paid with: the item's own reading says so (a receipt), or the receipt it
  came with as one purchase does (an invoice whose mail carried its receipt, lib/inkorg/pairs.ts). Best effort: a
  pairing that cannot be read is no card."""
  own = _card_of(item.get("extracted_data"))
  if own or kind != "supplier_invoice":
    return own
  try:
    siblings = await inkorg_pairs_read.read_delivery_siblings(session, company_id, item)
    items = siblings["items"]
    if len(items) < 2:
      return None
    pairing = inkorg_pairs.pair_inbox_items(items, {"arrival_ids": siblings["arrival_ids"]}).get(str(item["id"]))
    if not pairing or pairing.get("role") != "invoice":
      return None
    receipt = next((other for other in items if str(other["id"]) == str(pairing.get("receipt_item_id"))), None)
    return _card_of(receipt.get("extracted_data") if receipt else None)
  except Exception:
    return None


async def _payment_card(session: AsyncSession, company_id: Any, item: dict[str, Any], kind: str) -> str | None:
  """The card that paid the purchase, as far as matching may lean on it: the read number only when it is one of the
  company's own cards (known_cards.py). A misread number (crm#1534) would otherwise contradict, and so turn away, the
  very row its real card paid. Best effort: a check that cannot be read is no card."""
  card = await _read_payment_card(session, company_id, item, kind)
  if not card:
    return None
  try:
    return card if card in await read_known_cards(session, company_id, [card]) else None
  except Exception:
    # An unchecked card counts as unknown, which only leaves the card out of the match, never makes a wrong one.
    return None


def _default_rate_for(session: AsyncSession) -> RateFor:
  async def rate_for(currency: str, iso_date: str) -> Number | None:
    rate = await riksbanken.fetch_exchange_rate(currency, iso_date, session)
    return rate["rate"] if rate and to_double(rate["rate"]) > 0 else None

  return rate_for


def _arrived_on(created_at: object, today: str) -> str:
  """`item.created_at ? todayIsoStockholm(new Date(item.created_at)) : today`."""
  if not created_at:
    return today
  if isinstance(created_at, datetime):
    return today_iso_stockholm(created_at)
  ms = js_date_parse_ms(str(created_at))
  if ms is None:
    raise ValueError("Invalid time value")
  return today_iso_stockholm(datetime.fromtimestamp(ms / 1000, UTC))


class _ItemFacts(TypedDict):
  facts: BankMatchFacts
  # Its kronor value: itself for a kronor document, through Riksbanken's rate on its date otherwise, None when no rate
  # can be had.
  amount_sek: Number | None


async def _item_facts(
  session: AsyncSession, company_id: Any, item: dict[str, Any], rules: BankMatchRefreshRules, deps: BankMatchRefreshDeps, today: str
) -> _ItemFacts | None:
  """What an item says about its payment (facts.py), from its one reading, its supplier card and the card it was paid
  with, and its kronor value; None for a document the bank does not pay. The same for the item checked and for every
  rival it is weighed against, so both sides read one item alike."""
  reading = await reading_load.load_document_reading(session, company_id, {"item": item}, rules.peppol_reader)
  supplier = await _supplier_card(session, company_id, item.get("matched_supplier_id"))
  arrived_on = _arrived_on(item.get("created_at"), today)
  read = bank_match_facts(reading, supplier, arrived_on)  # type: ignore[arg-type]
  if not read:
    return None
  facts: BankMatchFacts = {**read, "card_last4": await _payment_card(session, company_id, item, read["kind"])}
  amount_sek: Number | None = facts["amount"] if currency_utils.is_kronor_currency(facts["currency"]) else None
  if amount_sek is None:
    rate = await (deps.rate_for or _default_rate_for(session))(facts["currency"], facts["issue_date"] or arrived_on)
    amount_sek = currency_utils.sek_of_foreign(facts["amount"], rate) if rate is not None else None
  return {"facts": facts, "amount_sek": amount_sek}


async def _read_open_items(session: AsyncSession, company_id: Any) -> list[dict[str, Any]]:
  """The open queue: received, with a document, not yet converted, booked, paired or archived."""
  read = await repository.fetch(
    session,
    f"""
      SELECT {ITEM_COLUMNS}, {INBOX_ITEM_DOCUMENT_HOLD} FROM invoice_inbox_items
      WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND status = 'received' AND document_id IS NOT NULL AND {_OPEN}
      ORDER BY created_at DESC LIMIT {OPEN_ITEMS_SCANNED}
    """,
    {"c": str(company_id)},
  )
  if read.error is not None:
    raise _fail("open inbox item read", read.error)
  return [row for row in (with_document_hold(r) for r in read.rows) if is_open_inbox_item(row)]


async def _rivals_for(
  session: AsyncSession,
  company_id: Any,
  item: dict[str, Any],
  contested: Sequence[ProposableBankRow],
  rules: BankMatchRefreshRules,
  deps: BankMatchRefreshDeps,
  today: str,
) -> list[BankMatchRival] | None:
  """The other open items the contested rows could pay, read as each reads itself; None when they cannot all be
  weighed (more than RIVALS_READ, or one that cannot be read), and then no late claim is proposed."""
  open_items = deps.open_items if deps.open_items is not None else await _read_open_items(session, company_id)
  candidates = [other for other in open_items if str(other["id"]) != str(item["id"]) and may_be_paid_by(other.get("extracted_data"), contested)]
  if len(candidates) > RIVALS_READ:
    return None
  rivals: list[BankMatchRival] = []
  for other in candidates:
    try:
      read = await _item_facts(session, company_id, other, rules, deps, today)
    except Exception:
      return None
    if read:
      rivals.append({"facts": read["facts"], "amount_sek": read["amount_sek"]})
  return rivals


async def _look_again_at_others(
  session: AsyncSession, company_id: Any, item_id: str, row_ids: Sequence[str], rules: BankMatchRefreshRules, deps: BankMatchRefreshDeps
) -> OthersChecked:
  """The other open items whose standing proposal names one of `row_ids`, looked at again once, without looking
  further. One that cannot be read keeps its answer and counts as failed; so does a failed read of who they are."""
  read = await repository.fetch(
    session,
    f"""
      SELECT id FROM invoice_inbox_items
      WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND CAST(bank_match_transaction_id AS text) = ANY(:rows) AND id <> CAST(CAST(:id AS text) AS uuid)
        AND {_OPEN}
      LIMIT {OTHERS_RECHECKED}
    """,
    {"c": str(company_id), "rows": list(row_ids[:100]), "id": item_id},
  )
  if read.error is not None:
    return {"checked": 0, "failed": 1}
  ids = [str(row["id"]) for row in read.rows]
  failed = 0
  for other_id in ids:
    try:
      await refresh_inbox_item_bank_match(
        session, company_id, other_id, rules, BankMatchRefreshDeps(rate_for=deps.rate_for, today=deps.today, recheck_others=False)
      )
    except Exception:
      failed += 1
  return {"checked": len(ids), "failed": failed}


async def refresh_inbox_item_bank_match(
  session: AsyncSession, company_id: Any, inbox_item_id: str, rules: BankMatchRefreshRules, deps: BankMatchRefreshDeps | None = None
) -> BankMatchRefreshOutcome:
  """Look in the bank for this item's payment and record the answer. Reads the item, its one reading and its supplier
  card, the bank rows nothing else claims around its dates, and, for a late payment that could be proposed, the other
  open items the row could pay; then decides (decide.py)."""
  deps = deps or BankMatchRefreshDeps()
  read = await repository.fetch(
    session,
    f"""
      SELECT {ITEM_COLUMNS}, {INBOX_ITEM_DOCUMENT_HOLD} FROM invoice_inbox_items
      WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)
    """,
    {"id": str(inbox_item_id), "c": str(company_id)},
  )
  if read.error is not None:
    raise _fail("inbox item read", read.error)
  if read.first is None:
    return {"status": "not_found"}
  item = with_document_hold(read.first)
  if item.get("status") == "processing":
    return {"status": "pending"}
  if not is_open_inbox_item(item):
    return {"status": "closed"}

  today = deps.today or today_iso_stockholm()
  own = await _item_facts(session, company_id, item, rules, deps, today)

  decision: BankMatchDecision | None = None
  claimable: list[str] = []
  if own:
    facts = own["facts"]
    window = search_range(facts, today)
    rows = await search_proposable_bank_rows(
      session,
      company_id,
      {
        "inbox_item_id": str(item["id"]),
        "document_id": _str_or_none(item.get("document_id")),
        "direction": facts["direction"],
        "from_": window["from"],
        "to": window["to"],
        "currency": facts["currency"],
        "amount": to_double(facts["amount"]),
        "amount_sek": None if own["amount_sek"] is None else to_double(own["amount_sek"]),
        "converted_tolerance": CONVERTED_AMOUNT_TOLERANCE_PERCENT,
      },
    )
    claims = bank_row_claims(facts, rows, rules, own["amount_sek"])
    claimable = [str(row["id"]) for row in claims["claimable"]]
    candidates: Sequence[ProposableBankRow] = rows
    rivals: list[BankMatchRival] = []
    if claims["contested"]:
      found = await _rivals_for(session, company_id, item, claims["contested"], rules, deps, today)  # type: ignore[arg-type]
      if found is not None:
        rivals = found
      else:
        # The rivals cannot all be weighed: no late claim, the rest as always.
        contested = {str(row["id"]) for row in claims["contested"]}
        candidates = [row for row in rows if row["id"] not in contested]
    decision = decide_bank_match(facts, candidates, rules, own["amount_sek"], rivals)

  source_key = bank_match_check_key(item)
  unchanged = (
    item.get("bank_match_checked_at") is not None
    and item.get("bank_match_source_key") == source_key
    and _str_or_none(item.get("bank_match_transaction_id")) == (decision["transaction_id"] if decision else None)
    and item.get("bank_match_basis") == (decision["basis"] if decision else None)
    and item.get("bank_match_evidence_level") == (decision["evidence_level"] if decision else None)
  )
  if unchanged:
    return {"status": "unchanged", "decision": decision}

  # Only while the item is still open: a booking or a pairing that landed since the read wins, and its item keeps no
  # proposal.
  written = await repository.fetch(
    session,
    f"""
      UPDATE invoice_inbox_items SET bank_match_transaction_id = CAST(CAST(:t AS text) AS uuid), bank_match_basis = :basis,
             bank_match_evidence_level = :level, bank_match_checked_at = :at, bank_match_source_key = :key
      WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid) AND {_OPEN}
    """,
    {
      "t": decision["transaction_id"] if decision else None,
      "basis": decision["basis"] if decision else None,
      "level": decision["evidence_level"] if decision else None,
      "at": datetime.now(UTC),
      "key": source_key,
      "id": str(item["id"]),
      "c": str(company_id),
    },
  )
  if written.error is not None:
    raise _fail("proposal write", written.error)

  if not deps.recheck_others or not claimable:
    return {"status": "updated", "decision": decision}
  others = await _look_again_at_others(session, company_id, str(item["id"]), claimable, rules, deps)
  if others["checked"] > 0 or others["failed"] > 0:
    return {"status": "updated", "decision": decision, "others": others}
  return {"status": "updated", "decision": decision}


def _is_number(value: object) -> bool:
  return isinstance(value, int | float | Decimal) and not isinstance(value, bool)


def may_be_paid_by(extracted: object, rows: Sequence[Mapping[str, Any]]) -> bool:
  """Whether one of the arrived rows could be this item's payment: the same amount in the same currency, or, in
  another currency, a row naming its supplier (the amount is then compared through the rate by the refresh). A cheap
  superset of what the refresh can propose, read off the item's own extracted_data."""
  read = extracted if isinstance(extracted, dict) else None
  totals = read.get("totals") if read else None
  total = totals.get("total") if isinstance(totals, dict) else None
  if not _is_number(total) or not math.isfinite(to_double(total)) or to_double(total) == 0:
    return False
  facts = underlag_payment_facts(read)
  supplier = facts["supplier"]

  def could_pay(row: Mapping[str, Any]) -> bool:
    currency = (row.get("currency") or "SEK").upper()
    if currency == facts["currency"]:
      return abs(abs(to_double(row["amount"])) - abs(to_double(total))) <= 0.01
    if not supplier:
      return False
    return any(bool(t) and calculate_merchant_similarity(supplier, t) >= NAME_AGREEMENT for t in (row.get("merchant_name"), row.get("description")))

  return any(could_pay(row) for row in rows)


async def refresh_inbox_bank_matches_for_transactions(
  session: AsyncSession, company_id: Any, transactions: Sequence[Mapping[str, Any]], rules: BankMatchRefreshRules, deps: BankMatchRefreshDeps | None = None
) -> dict[str, int]:
  """Bank rows arrived: look again at the open items one of them could pay. One item that cannot be read does not
  stop the others: it is counted in `failed` and keeps the answer it had. The open queue read here is every check's
  rivals too, and no check looks further: every item a new row could pay is looked at here anyway."""
  deps = deps or BankMatchRefreshDeps()
  rows = [
    t
    for t in transactions
    if (not t.get("company_id") or str(t["company_id"]) == str(company_id))
    and not t.get("journal_entry_id")
    and not t.get("is_ignored")
    and to_double(t["amount"]) != 0
  ]
  if not rows:
    return {"items_checked": 0, "failed": 0}

  open_items = await _read_open_items(session, company_id)
  candidates = [item for item in open_items if may_be_paid_by(item.get("extracted_data"), rows)][:ITEMS_REFRESHED_PER_ARRIVAL]
  failed = 0
  for item in candidates:
    try:
      await refresh_inbox_item_bank_match(session, company_id, str(item["id"]), rules, replace(deps, recheck_others=False, open_items=open_items))
    except Exception:
      failed += 1
  return {"items_checked": len(candidates), "failed": failed}
