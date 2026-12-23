"""Hard blocks on booking (accounted#130): what a booking review rule judges and matches (src/lib/booking-review/match.ts,
and the python_service helpers booking_review_vat_classes, grant_counterparty_key, booking_review_entry_parties and
booking_review_entry_matches of migrations 20261031150000 and 20261109170100).

A booking review rule (booking_review_rules) names what a person always reviews before it is booked: accounts, a
counterparty, an amount from, a VAT treatment, or any mix. A booking of a purchase (BOOKING_REVIEW_SOURCES) matches when
every criterion the rule sets matches: the verifikat touches any of the accounts; its VAT lines carry the treatment; and
one party it books (a bank row, the supplier invoice's supplier, the underlag's seller) has the counterparty's identity
and moves at least the amount in SEK, the two judged together, so a samlingsverifikat matches when one of its rows does.

The TS kept this twice, for the doors and in SQL for commit_journal_entry; here both ask the one rule_matches. The doors
ask first (booking_review_check, booking_review_operation_gate, booking_review_proposals), so a refusal at the commit is
the last line, not the first. The rules are read and written in booking_review_rules, the RPCs are booking_review_rpc.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, TypedDict, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.shared_types import JournalEntrySourceType
from api.money import round_ore
from api.vat.moms_box_mapping import booking_vat_role

type BookingReviewVatClass = Literal["standard_25", "reduced_12", "reduced_6", "reverse_charge", "none"]


# What a rule judges a journal entry by, per source type: bank_rows, the bank rows it books (bank_booking_context; a draft
# that books none is never matched); supplier_invoice, the invoice it registers, or under kontantmetoden pays (then also
# its bank rows), by the supplier card's name and the total in SEK; inbox_item, the Inkorg underlag booked without a bank
# row or as an utlägg, by the reading's seller when present, never the claimant, and the gross; None, never matched. Every
# source type is listed (tests/bookkeeping/test_booking_review_match.py): a new one needs a decision whether a block holds
# it.
type BookingReviewSource = Literal["bank_rows", "supplier_invoice", "inbox_item"]

BOOKING_REVIEW_VAT_CLASSES: tuple[BookingReviewVatClass, ...] = ("standard_25", "reduced_12", "reduced_6", "reverse_charge", "none")

BOOKING_REVIEW_SOURCES: Mapping[JournalEntrySourceType, BookingReviewSource | None] = {
  "bank_transaction": "bank_rows",
  "manual": "bank_rows",
  "supplier_invoice_registered": "supplier_invoice",
  "supplier_invoice_cash_payment": "supplier_invoice",
  "inbox_item": "inbox_item",
  # The payment of a registered invoice settles a purchase judged when it was registered: 2440 against the bank, no VAT.
  # Attest governs paying it, and match_batch_allocate posts it where no person's review can stamp.
  "supplier_invoice_paid": None,
  # The invoice's own registration lines on the other side, judged with it.
  "supplier_credit_note": None,
  # The company's own issued documents and their payments: the booking follows the invoice 1:1, and refusing it leaves an
  # issued invoice outside the books.
  "invoice_created": None,
  "invoice_paid": None,
  "invoice_cash_payment": None,
  "credit_note": None,
  "reminder_fee": None,
  "rot_rut_payout": None,
  "rot_rut_reclaim": None,
  "rot_rut_reclassification": None,
  "customer_loss": None,
  "counterparty_setoff": None,
  "collection_settlement": None,
  "stripe_payout": None,
  "webshop_order": None,
  "pos_daily_sales": None,
  # An utlägg is judged on its cost lines and gross. Its seller comes from the Inkorg reading when there is one; the
  # claimant is never a counterparty.
  "expense_claim": "inbox_item",
  "supplier_invoice_privately_paid": None,
  # Repaying a booked claim, directly or on a payslip, moves only the liability and the bank. The purchase was judged when
  # the claim was registered.
  "expense_payout": None,
  "salary_payment": None,
  # Corrections and history: storno and rättelse (BFL 5 kap 5 §), imports.
  "storno": None,
  "correction": None,
  "import": None,
  "opening_balance": None,
  # Period and year-end mechanics, posted from what is already booked.
  "year_end": None,
  "result_appropriation": None,
  "vat_settlement": None,
  "currency_revaluation": None,
  "accrual": None,
  "system": None,
  "tax_account": None,
}


class BookingReviewRule(TypedDict):
  """A version of a rule as booking_review_rules keeps it (JSON values, the amount a Decimal)."""

  id: str
  # The rule across its versions: the id of its first version.
  rule_id: str
  version: int
  accounts: list[str] | None
  counterparty_key: str | None
  counterparty_label: str | None
  amount_from_sek: Decimal | None
  vat_treatment: BookingReviewVatClass | None
  note: str | None
  valid_from: str
  created_by: str
  created_at: str
  revoked_at: str | None
  revoked_by: str | None
  revoked_reason: Literal["archived", "superseded"] | None


class MatchedBookingReviewRule(TypedDict):
  """A matched rule as a decision records it."""

  id: str
  rule_id: str
  version: int


@dataclass(frozen=True, slots=True)
class BookingReviewBankRow:
  """One party a booking books: grant_counterparty_key of it ('' when its text names no one) and what it moves in SEK,
  without sign (None when the ledger does not say: it reaches no amount)."""

  counterparty_key: str
  amount_sek: Decimal | None


@dataclass(frozen=True, slots=True)
class BookingReviewFacts:
  """What a booking is judged on: every account the verifikat touches (or, for a suggestion, the accounts it names), the
  parties it books, and the VAT its lines carry. `vat_classes` is None when not known yet (a suggestion without a VAT
  treatment): any VAT criterion then counts as met, so it asks."""

  accounts: Sequence[str]
  bank_rows: Sequence[BookingReviewBankRow]
  vat_classes: Sequence[BookingReviewVatClass] | None


def _amount(value: Any) -> Decimal:
  """`Number(x) || 0`: what is no number (a staged preview's lines are JSON) counts as 0."""
  try:
    amount = Decimal(str(value)) if value is not None else Decimal(0)
  except InvalidOperation:
    return Decimal(0)
  return Decimal(0) if amount.is_nan() else amount


def vat_classes_from_lines(lines: Sequence[Mapping[str, Any]]) -> list[BookingReviewVatClass]:
  """match.ts vatClassesFromLines (booking_review_vat_classes in SQL): the VAT classes a verifikat's lines carry, sorted.
  A line on an omvänd-betalningsskyldighet or import account is reverse_charge; one on another utgående moms account is
  its rate; ingående moms (264x) is the rate whose share of the gross it is, within half a percentage point, and all
  three at any other share, so a block on a rate never misses it; none without a VAT line. The gross is the larger side
  of the lines off 26xx."""
  classes: set[BookingReviewVatClass] = set()
  vat, debit, credit = Decimal(0), Decimal(0), Decimal(0)
  for line in lines:
    role = booking_vat_role(line["account_number"])
    d, c = _amount(line.get("debit_amount")), _amount(line.get("credit_amount"))
    if role == "input":
      vat += d - c
    elif role == "not_vat":
      debit += d
      credit += c
    elif role != "other_vat":
      classes.add(role)
  # In öre, as the database sums numeric: lines that net to zero carry no input VAT.
  vat = round_ore(vat)
  if vat != 0:
    gross = max(round_ore(debit), round_ore(credit))
    share = abs(vat) / gross if gross > 0 else None
    rates: tuple[tuple[Decimal, BookingReviewVatClass], ...] = (
      (Decimal("0.25"), "standard_25"),
      (Decimal("0.12"), "reduced_12"),
      (Decimal("0.06"), "reduced_6"),
    )
    near = next((name for rate, name in rates if share is not None and abs(share - rate / (1 + rate)) <= Decimal("0.005")), None)
    classes.update((near,) if near is not None else ("standard_25", "reduced_12", "reduced_6"))
  return sorted(classes) if classes else ["none"]


# Payment processors and rails whose name every purchase through them shares: no identity of their own.
_RAILS = frozenset(
  (
    *("paypal", "klarna", "izettle", "zettle", "iz", "sq", "sp", "sumup", "google", "stripe", "payu", "mollie"),
    *("swish", "bankgiro", "plusgiro", "autogiro", "kortköp", "kort", "internet bet", "överföring", "insättning"),
  )
)


def grant_counterparty_key(merchant_name: str | None, original_description: str | None, description: str | None) -> str:
  """match.ts grantCounterpartyKey (grant_counterparty_key in SQL): a bank row's counterparty identity (the merchant name,
  else the bank's original description, else the description, normalized), '' when the text names no one, is shorter
  than two characters, or is only a payment rail."""
  from api.bookkeeping.counterparty_templates import names_counterparty, normalize_counterparty_name

  raw = merchant_name or original_description or description
  if not raw or not names_counterparty(raw):
    return ""
  key = normalize_counterparty_name(raw)
  if len(key) < 2 or key in _RAILS or not any(ch.isalpha() for ch in key):
    return ""
  return key


def bank_row_facts(tx: Mapping[str, Any]) -> BookingReviewBankRow:
  """bankRowFacts: a bank row as a rule judges it."""
  sek = tx.get("amount_sek")
  return BookingReviewBankRow(
    grant_counterparty_key(tx.get("merchant_name"), tx.get("original_description"), tx.get("description")),
    abs(_amount(sek if sek is not None else tx["amount"])),
  )


def vat_classes_of_treatment(treatment: str | None) -> list[BookingReviewVatClass] | None:
  """vatClassesOfTreatment: the VAT a suggestion's treatment books, before there are lines; None when it names none, so a
  VAT criterion counts as met and the suggestion asks."""
  match treatment:
    case "standard_25" | "reduced_12" | "reduced_6":
      return [treatment]
    case "reverse_charge" | "reverse_charge_domestic":
      return ["reverse_charge"]
    case "export" | "exempt":
      return ["none"]
    case _:
      return None


def facts_from_lines(lines: Sequence[Mapping[str, Any]], bank_rows: Sequence[BookingReviewBankRow]) -> BookingReviewFacts:
  """factsFromLines: the facts of a verifikat's lines and the parties it books."""
  return BookingReviewFacts(list(dict.fromkeys(line["account_number"] for line in lines)), bank_rows, vat_classes_from_lines(lines))


def rule_matches(rule: BookingReviewRule, facts: BookingReviewFacts) -> bool:
  """ruleMatches: whether the rule matches the booking, every criterion it sets. An archived version never does."""
  if rule["revoked_at"]:
    return False
  if rule["accounts"] and not any(account in facts.accounts for account in rule["accounts"]):
    return False
  if rule["vat_treatment"] and facts.vat_classes is not None and rule["vat_treatment"] not in facts.vat_classes:
    return False
  key, amount_from = rule["counterparty_key"], rule["amount_from_sek"]
  if key is None and amount_from is None:
    return True
  return any(
    (key is None or row.counterparty_key == key) and (amount_from is None or (row.amount_sek is not None and row.amount_sek >= amount_from))
    for row in facts.bank_rows
  )


def match_booking_review_rules(rules: Sequence[BookingReviewRule], facts: BookingReviewFacts) -> list[MatchedBookingReviewRule]:
  """matchBookingReviewRules: the active rules that match the booking, as a decision records them."""
  return [{"id": r["id"], "rule_id": r["rule_id"], "version": r["version"]} for r in rules if rule_matches(r, facts)]


# booking_review_entry_parties before its counterparty key: the text columns grant_counterparty_key reads, and the SEK
# amount without sign.
_PARTIES = text("""
  WITH entry AS (
    SELECT je.id, je.source_type, je.source_id, je.bank_booking_context
      FROM public.journal_entries je
     WHERE je.id = CAST(CAST(:entry_id AS text) AS uuid) AND je.company_id = :company_id
  )
  SELECT 'bank_row' AS kind, t.merchant_name AS name, t.original_description, t.description, abs(coalesce(t.amount_sek, t.amount)) AS amount_sek
    FROM entry e
   CROSS JOIN LATERAL jsonb_array_elements(coalesce(e.bank_booking_context, '[]'::jsonb)) AS c(item)
    JOIN public.transactions t ON t.id = (c.item->>'transaction_id')::uuid AND t.company_id = :company_id
  UNION ALL
  SELECT 'supplier_invoice', s.name, NULL, NULL, abs(coalesce(si.total_sek, si.total * coalesce(si.exchange_rate, 1)))
    FROM entry e
    JOIN public.supplier_invoices si ON si.id = e.source_id AND si.company_id = :company_id
    JOIN public.suppliers s ON s.id = si.supplier_id AND s.company_id = :company_id
   WHERE e.source_type IN ('supplier_invoice_registered', 'supplier_invoice_cash_payment')
  UNION ALL
  SELECT 'inbox_item', n.name, NULL, NULL, g.gross
    FROM entry e
    JOIN public.invoice_inbox_items i ON i.id = e.source_id AND i.company_id = :company_id
    LEFT JOIN public.suppliers s ON s.id = i.matched_supplier_id AND s.company_id = :company_id
   CROSS JOIN LATERAL (
     SELECT greatest(coalesce(sum(l.debit_amount), 0), coalesce(sum(l.credit_amount), 0)) AS gross
       FROM public.journal_entry_lines l
      WHERE l.journal_entry_id = e.id AND l.account_number !~ '^26'
   ) g
   CROSS JOIN LATERAL (VALUES (s.name), (i.extracted_data->'supplier'->>'name')) AS n(name)
   WHERE e.source_type = 'inbox_item'
  UNION ALL
  SELECT 'expense_claim', i.extracted_data->'supplier'->>'name', NULL, NULL, ec.amount_sek
    FROM entry e
    JOIN public.expense_claims ec ON ec.id = e.source_id AND ec.company_id = :company_id
    LEFT JOIN public.invoice_inbox_items i ON i.id = nullif(ec.metadata->>'inbox_item_id', '')::uuid AND i.company_id = :company_id
   WHERE e.source_type = 'expense_claim'
""")


@dataclass(frozen=True, slots=True)
class BookingReviewParty(BookingReviewBankRow):
  """A party with its kind: a bank row, the supplier invoice's supplier, the underlag's seller."""

  kind: str


async def booking_review_entry_parties(session: AsyncSession, company_id: UUID | str, entry_id: UUID | str) -> list[BookingReviewParty]:
  """`booking_review_entry_parties(p_company_id, p_entry_id)`: the parties a rule's counterparty and amount are judged
  on. The claimant of an utlägg is never one; its seller comes from the Inkorg reading when there is one."""
  rows = await session.execute(_PARTIES, {"company_id": str(company_id), "entry_id": str(entry_id)})
  return [BookingReviewParty(grant_counterparty_key(r.name, r.original_description, r.description), r.amount_sek, r.kind) for r in rows]


_COLUMNS = (
  "id, rule_id, version, accounts, counterparty_key, counterparty_label, amount_from_sek, vat_treatment, note, valid_from,"
  + " created_by, created_at, revoked_at, revoked_by, revoked_reason"
)


def _rule(row: Any) -> BookingReviewRule:
  return cast(BookingReviewRule, {**pg_row(row), "amount_from_sek": row["amount_from_sek"]})


async def active_booking_review_rules(session: AsyncSession, company_id: UUID | str, *, in_force_only: bool = False) -> list[BookingReviewRule]:
  """The company's active rules, oldest first; `in_force_only` leaves out one dated ahead, as the commit gate does."""
  rows = await session.execute(
    text(f"""
      SELECT {_COLUMNS} FROM public.booking_review_rules
       WHERE company_id = :c AND revoked_at IS NULL AND (NOT :in_force_only OR valid_from <= now())
       ORDER BY created_at, id
    """),
    {"c": str(company_id), "in_force_only": in_force_only},
  )
  return [_rule(r) for r in rows.mappings()]


async def all_booking_review_rules(session: AsyncSession, company_id: UUID | str) -> list[BookingReviewRule]:
  """Every version of every rule, newest first."""
  rows = await session.execute(
    text(f"SELECT {_COLUMNS} FROM public.booking_review_rules WHERE company_id = :c ORDER BY created_at DESC LIMIT 500"), {"c": str(company_id)}
  )
  return [_rule(r) for r in rows.mappings()]


async def booking_review_entry_matches(session: AsyncSession, company_id: UUID | str, entry_id: UUID | str) -> list[MatchedBookingReviewRule]:
  """`booking_review_entry_matches(p_company_id, p_entry_id)`: the company's active rules the draft matches, every
  criterion a rule sets, oldest first, as `{id, rule_id, version}`. A bank booking or a manual entry that books no bank
  row is never matched."""
  params = {"company_id": str(company_id), "entry_id": str(entry_id)}
  rules = await active_booking_review_rules(session, company_id, in_force_only=True)
  if not rules:
    return []

  entry = (
    await session.execute(
      text("""
        SELECT je.source_type, jsonb_array_length(coalesce(je.bank_booking_context, '[]'::jsonb)) AS bank_rows
          FROM public.journal_entries je
         WHERE je.id = CAST(CAST(:entry_id AS text) AS uuid) AND je.company_id = :company_id
      """),
      params,
    )
  ).one_or_none()
  source = BOOKING_REVIEW_SOURCES.get(entry.source_type) if entry is not None else None
  if source is None or (source == "bank_rows" and entry.bank_rows == 0):
    return []

  lines = [
    dict(r)
    for r in (
      await session.execute(
        text("""
          SELECT l.account_number, l.debit_amount, l.credit_amount FROM public.journal_entry_lines l
           WHERE l.journal_entry_id = CAST(CAST(:entry_id AS text) AS uuid)
        """),
        params,
      )
    ).mappings()
  ]
  return match_booking_review_rules(rules, facts_from_lines(lines, await booking_review_entry_parties(session, company_id, entry_id)))
