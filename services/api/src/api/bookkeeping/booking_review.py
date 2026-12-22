"""Hard blocks on booking (accounted#130): the rule writers, the reviewed commit and the matching
(src/lib/booking-review/rules.ts and match.ts, src/lib/bookkeeping/booking-review-commit.ts, and the python_service
RPCs save_booking_review_rule, archive_booking_review_rule and commit_reviewed_journal_entry of migration
20261031150000 with their helpers booking_review_vat_classes and grant_counterparty_key).

The matching commit_journal_entry asks last (booking_review_entry_matches and its helpers, bookkeeping.delta.29) is
ported. The three RPCs are stubs (PLAN 4.10), needed by platform.tests.04
(tests/integrity/test_pg_booking_review_rules.py); bookkeeping.api.13 ports them with src/lib/booking-review. The
refusals are the RPCs' RAISEs: an exception whose message starts with the code (BOOKING_REVIEW_RULE_FORBIDDEN, ...) and
whose `code` is the SQLSTATE, as api.bookkeeping.journal_rpc.RpcError.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.vat.moms_box_mapping import booking_vat_role

type BookingReviewVatClass = Literal["standard_25", "reduced_12", "reduced_6", "reverse_charge", "none"]


async def save_booking_review_rule(
  session: Any,
  company_id: UUID | str,
  accounts: Sequence[str] | None = None,
  counterparty: str | None = None,
  amount_from_sek: Decimal | int | None = None,
  vat_treatment: str | None = None,
  note: str | None = None,
  supersedes: UUID | str | None = None,
) -> dict[str, Any]:
  """`save_booking_review_rule(...)`: `{ok, id, rule_id, version, superseded_id}`, by an owner or admin of the
  company from a signed-in session, logged to audit_log."""
  raise PortStub("supabase/migrations/20261031150000_*.sql:save_booking_review_rule")


async def archive_booking_review_rule(session: Any, company_id: UUID | str, rule_id: UUID | str) -> dict[str, Any]:
  """`archive_booking_review_rule(p_company_id, p_rule_id)`: `{ok, id, rule_id, version}` of the archived version."""
  raise PortStub("supabase/migrations/20261031150000_*.sql:archive_booking_review_rule")


async def commit_reviewed_journal_entry(
  session: Any,
  company_id: UUID | str,
  entry_id: UUID | str,
  reviewer_id: UUID | str | None = None,
  rubric_version: str | None = None,
  actor_label: str | None = None,
) -> dict[str, int]:
  """`commit_reviewed_journal_entry(...)`: a person's reviewed commit, stamped in booking_review_stamps in the same
  transaction; `{voucher_number}`. The session's user reviews; the user-less server path names the reviewer."""
  raise PortStub("supabase/migrations/20261031150000_*.sql:commit_reviewed_journal_entry")


def _amount(value: Any) -> Decimal:
  return Decimal(str(value)) if value is not None else Decimal(0)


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
  if vat != 0:
    gross = max(debit, credit)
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


# match.ts BOOKING_REVIEW_SOURCES: the source types a rule judges. Storno, rättelse, imports, the company's own issued
# documents, settlements of what was judged at registration, and period and year-end mechanics are never matched.
_BANK_ROW_SOURCES = ("bank_transaction", "manual")
_REVIEW_SOURCES = (*_BANK_ROW_SOURCES, "supplier_invoice_registered", "supplier_invoice_cash_payment", "inbox_item", "expense_claim")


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
class BookingReviewParty:
  """One party a booking books: a bank row, the supplier invoice's supplier, the underlag's seller."""

  kind: str
  counterparty_key: str
  amount_sek: Decimal | None


async def booking_review_entry_parties(session: AsyncSession, company_id: UUID | str, entry_id: UUID | str) -> list[BookingReviewParty]:
  """`booking_review_entry_parties(p_company_id, p_entry_id)`: the parties a rule's counterparty and amount are judged
  on. The claimant of an utlägg is never one; its seller comes from the Inkorg reading when there is one."""
  rows = await session.execute(_PARTIES, {"company_id": str(company_id), "entry_id": str(entry_id)})
  return [BookingReviewParty(r.kind, grant_counterparty_key(r.name, r.original_description, r.description), r.amount_sek) for r in rows]


def _meets_party(rule: Any, parties: Sequence[BookingReviewParty]) -> bool:
  """The counterparty and the amount are judged on one party together, so a samlingsverifikat matches when one does."""
  if rule.counterparty_key is None and rule.amount_from_sek is None:
    return True
  return any(
    (rule.counterparty_key is None or p.counterparty_key == rule.counterparty_key)
    and (rule.amount_from_sek is None or (p.amount_sek is not None and p.amount_sek >= rule.amount_from_sek))
    for p in parties
  )


async def booking_review_entry_matches(session: AsyncSession, company_id: UUID | str, entry_id: UUID | str) -> list[dict[str, Any]]:
  """`booking_review_entry_matches(p_company_id, p_entry_id)`: the company's active rules the draft matches, every
  criterion a rule sets, oldest first, as `{id, rule_id, version}`. A bank booking or a manual entry that books no bank
  row is never matched."""
  params = {"company_id": str(company_id), "entry_id": str(entry_id)}
  rules = (
    await session.execute(
      text("""
        SELECT r.id, r.rule_id, r.version, r.accounts, r.vat_treatment, r.counterparty_key, r.amount_from_sek, r.valid_from <= now() AS in_force
          FROM public.booking_review_rules r
         WHERE r.company_id = :company_id AND r.revoked_at IS NULL
         ORDER BY r.created_at, r.id
      """),
      params,
    )
  ).all()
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
  if entry is None or entry.source_type not in _REVIEW_SOURCES or (entry.source_type in _BANK_ROW_SOURCES and entry.bank_rows == 0):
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
  accounts = {line["account_number"] for line in lines}
  vat = vat_classes_from_lines(lines)
  parties = await booking_review_entry_parties(session, company_id, entry_id)
  return [
    {"id": str(r.id), "rule_id": str(r.rule_id), "version": r.version}
    for r in rules
    if r.in_force
    and (r.accounts is None or not accounts.isdisjoint(r.accounts))
    and (r.vat_treatment is None or r.vat_treatment in vat)
    and _meets_party(r, parties)
  ]
