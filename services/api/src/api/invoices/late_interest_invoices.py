"""src/lib/invoices/late-interest-invoices.ts (ported early by invoicing.api.15): Skapa räntefaktura (the Dröjsmålsränta
page), one unnumbered invoice draft per customer and currency, charging the dröjsmålsränta of the invoices it names. Nothing
is numbered, sent or booked here: the person reviews each draft and sends it like any invoice, and the verifikat is the
invoice's own (debit 1510, credit 8313).

Only an invoice the report says may be charged (is_late_interest_chargeable): paid in full, so its interest is final, and not
charged by a räntefaktura already. The interest is the report's, computed today. Each line books 8313 (Ränteintäkter från
kortfristiga fordringar) under the outside_scope treatment: dröjsmålsränta is compensation for a late payment, not
consideration for a supply, so it carries no VAT and reaches no ruta (ML 8 kap. 2-3 §§). A seller outside the VAT register
states no treatment at all; its lines are momsfri like every other line it writes.

8313 is seeded into the company's chart when it is missing (a seeded chart starts without it), never reactivated when the
company turned it off.

The draft is marked is_late_interest_invoice, so it earns no dröjsmålsränta of its own and prints no late-payment terms. Each
invoice it charges gets late_interest_invoice_id, set only where no räntefaktura holds it (a cancelled one releases it): two
clicks at once cannot charge one late payment twice. The loser's draft is rolled back, which leaves no gap: it has no number.
Deleting a draft frees its invoices (ON DELETE SET NULL).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_backfill import backfill_standard_bas_accounts
from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.common.dates import invoice_due_date, today_iso_stockholm
from api.common.db_error import DatabaseError
from api.common.zod import js_trim
from api.currency.currency_utils import is_ledger_currency
from api.customers.invoice_defaults import invoice_marking_for_new_invoice, your_reference_for_new_invoice
from api.invoices import build_invoice_write
from api.invoices.consumer_credit import consumer_invoice_terms
from api.invoices.drafts import insert_invoice_items
from api.invoices.due_date import load_invoice_terms
from api.invoices.insert_row import insert_returning
from api.invoices.late_payment_interest_report import get_late_payment_interest_report, is_late_interest_chargeable
from api.invoices.pdf_parts import format_pdf_currency
from api.invoices.rows import select_one
from api.logging import Logger
from api.money import round_ore

# The account the interest is booked on (BAS 8313, Ränteintäkter från kortfristiga fordringar).
LATE_INTEREST_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "late_payment_interest_income")


@dataclass(eq=False)
class LateInterestRefusal(Exception):
  """A refusal by its registry code; raised to roll one draft back."""

  code: str
  details: dict[str, Any] | None = None


@dataclass(slots=True)
class CreatedLateInterestInvoices:
  created: list[dict[str, Any]] = field(default_factory=list)
  """{ invoice_id, customer_id, customer_name, currency, total, invoice_ids }: the drafts, and the late-paid invoices each charges."""
  failed: list[dict[str, Any]] = field(default_factory=list)
  """{ customer_id, customer_name, currency, invoice_ids, code, details? }."""


def late_interest_line_text(row: Mapping[str, Any], lang: str) -> str:
  """One line per charged invoice, in the customer's language, so the customer can check the interest."""
  amount = format_pdf_currency(row["paid_late_amount"], row["currency"], lang)
  if lang == "en":
    return f"Late payment interest, invoice {row['invoice_number']} (due {row['due_date']}): {amount} paid late, last payment {row['last_payment_date']}"
  return f"Dröjsmålsränta faktura {row['invoice_number']} (förfallodag {row['due_date']}): {amount} betalt för sent, sista betalning {row['last_payment_date']}"


def late_interest_notes(*, rate_is_override: bool, lang: str, consumer: bool = False) -> str:
  """The draft's message: how the interest was computed. A private customer is never charged more than the consumer ceiling,
  so the agreed rate is said to stop there (konsumentkreditlagen 4 kap. 4 §)."""
  if lang == "en":
    end = "from the due date to the payment date of each amount paid late."
    if rate_is_override and consumer:
      start = "Late payment interest at the agreed rate, for a private person at most the reference rate plus 20 percentage points a year"
    elif rate_is_override:
      start = "Late payment interest at the agreed rate"
    else:
      start = "Late payment interest under the Swedish Interest Act (räntelagen): the Riksbank's reference rate plus eight percentage points a year"
    return f"{start}, {end}"
  end = "från förfallodagen till betalningsdagen för varje belopp som betalats för sent."
  if rate_is_override and consumer:
    start = "Dröjsmålsränta enligt avtalad räntesats, för privatpersoner högst referensräntan plus 20 procentenheter per år"
  elif rate_is_override:
    start = "Dröjsmålsränta enligt avtalad räntesats"
  else:
    start = "Dröjsmålsränta enligt räntelagen: Riksbankens referensränta plus åtta procentenheter per år"
  return f"{start}, {end}"


async def create_late_interest_invoices(
  session: AsyncSession, company_id: UUID, user_id: UUID, invoice_ids: Sequence[str], log: Logger
) -> CreatedLateInterestInvoices | LateInterestRefusal:
  """createLateInterestInvoices. A failed read of the report or the settings raises (the TS's dbError)."""
  requested = list(dict.fromkeys(invoice_ids))
  today = today_iso_stockholm()
  report = await get_late_payment_interest_report(session, company_id, today)

  # Exactly what the page offered: every named invoice must still be one the report lets a räntefaktura charge, or nothing is
  # created.
  rows = {row["invoice_id"]: row for row in report["paid_late"]}
  refused = [id_ for id_ in requested if id_ not in rows or not is_late_interest_chargeable(rows[id_])]
  if not requested or refused:
    return LateInterestRefusal("LATE_INTEREST_NOT_CHARGEABLE", {"invoice_ids": refused})

  settings = await select_one(session, "SELECT vat_registered FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
  vat_registered = (settings or {}).get("vat_registered") is not False

  # A company chart starts small, without 8313: seed the BAS account, as the engine does for its own accounts. One the company
  # deactivated stays so, and the builder says the account is not active.
  await backfill_standard_bas_accounts(session, company_id, user_id, [LATE_INTEREST_ACCOUNT])

  # One draft per customer and currency: an invoice has one currency.
  groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
  for id_ in requested:
    row = rows[id_]
    groups.setdefault((row["customer_id"], row["currency"]), []).append(row)

  result = CreatedLateInterestInvoices()
  for (customer_id, currency), group in groups.items():
    try:
      # The savepoint is the TS's discard(): a draft that cannot claim its invoices goes with its lines.
      async with session.begin_nested():
        draft = await _create_one_draft(
          session, company_id, user_id, today=today, vat_registered=vat_registered, rate_is_override=report["rate_is_override"], rows=group
        )
      result.created.append(draft)
      continue
    except LateInterestRefusal as e:
      refusal = e
    except (DBAPIError, DatabaseError) as e:
      # One customer's failure is told beside the drafts already made, never in their place: a database error included, logged
      # here with its cause.
      log.error("late interest draft failed on a database call", error=repr(e), customerId=customer_id)  # noqa: TRY400
      refusal = LateInterestRefusal("INVOICE_CREATE_INSERT_FAILED")
    result.failed.append(
      {
        "customer_id": customer_id,
        "customer_name": group[0]["customer_name"],
        "currency": currency,
        "invoice_ids": [row["invoice_id"] for row in group],
        "code": refusal.code,
        **({"details": refusal.details} if refusal.details else {}),
      }
    )
  return result


def _shared(values: Sequence[str | None]) -> str | None:
  """The one value they all state, trimmed; None when they differ or state nothing."""
  stated = {js_trim(value) if value else "" for value in values}
  return next(iter(stated)) or None if len(stated) == 1 else None


async def _create_one_draft(
  session: AsyncSession, company_id: UUID, user_id: UUID, *, today: str, vat_registered: bool, rate_is_override: bool, rows: list[dict[str, Any]]
) -> dict[str, Any]:
  company = str(company_id)
  customer_id, currency = rows[0]["customer_id"], rows[0]["currency"]
  customer = await select_one(
    session, "SELECT * FROM customers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", {"id": customer_id, "c": company}
  )
  if customer is None:
    raise LateInterestRefusal("INVOICE_CUSTOMER_NOT_FOUND", {"customerId": customer_id})

  lang = "en" if customer["language"] == "en" else "sv"
  consumer = customer["customer_type"] == "individual"
  terms = await load_invoice_terms(session, company_id, customer["default_payment_terms"])
  due_date = invoice_due_date(today, consumer_invoice_terms(terms, customer["customer_type"], today))

  # The invoices charged: their Märkning and Er referens carry over when they all state the same one (a räntefaktura answers
  # those invoices).
  ids = [row["invoice_id"] for row in rows]
  sources = (
    await session.execute(
      text("SELECT invoice_marking, your_reference FROM invoices WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))"),
      {"c": company, "ids": ids},
    )
  ).all()

  input_: dict[str, Any] = {
    "customer_id": customer["id"],
    "invoice_date": today,
    "due_date": due_date,
    "currency": currency,
    "your_reference": your_reference_for_new_invoice(_shared([s.your_reference for s in sources]), customer),
    "invoice_marking": invoice_marking_for_new_invoice(_shared([s.invoice_marking for s in sources]), customer),
    "notes": late_interest_notes(rate_is_override=rate_is_override, lang=lang, consumer=consumer),
    "items": [
      {
        "line_type": "product",
        "description": late_interest_line_text(row, lang),
        "quantity": 1,
        "unit": "st",
        "unit_price": row["interest"],
        "vat_rate": 0,
        "revenue_account": LATE_INTEREST_ACCOUNT,
      }
      for row in rows
    ],
  }
  if vat_registered:
    input_ |= {"vat_treatment": "outside_scope", "delivery_country": None}
  build = await build_invoice_write.build_invoice_write_data(session, company_id=company_id, customer=customer, document_type="invoice", input_=input_)
  if not build.ok:
    if build.db_error is not None:
      raise build.db_error
    raise LateInterestRefusal(build.code or "INVOICE_CREATE_INSERT_FAILED", build.details)
  # Never book a foreign amount 1:1 as kronor (as convert_to_invoice and the order path): the builder leaves the rate null when
  # Riksbanken has none.
  if not is_ledger_currency(currency) and build.invoice_fields.get("exchange_rate") is None:
    raise LateInterestRefusal("LATE_INTEREST_FX_RATE_UNAVAILABLE", {"currency": currency})

  invoice = await insert_returning(
    session,
    "invoices",
    {
      "user_id": user_id,
      "company_id": company_id,
      "invoice_number": None,
      "status": "draft",
      "is_late_interest_invoice": True,
      **build.invoice_fields,
    },
  )
  await insert_invoice_items(session, invoice["id"], build.items)

  # Claim the charged invoices, only where they are still paid in full (a corrected payment can reopen one) and no
  # räntefaktura holds them. A stored link is released only by a cancelled räntefaktura: a link to any other (a draft another
  # click made since the report was read) is a claim that stands, so this matches fewer rows and the draft goes.
  claimed = (
    await session.execute(
      text("""
        UPDATE invoices AS i SET late_interest_invoice_id = CAST(:draft AS uuid)
         WHERE i.company_id = CAST(:c AS uuid) AND i.id = ANY(CAST(:ids AS uuid[])) AND i.status = 'paid'
           AND (i.late_interest_invoice_id IS NULL OR EXISTS (
             SELECT 1 FROM invoices h WHERE h.id = i.late_interest_invoice_id AND h.company_id = i.company_id AND h.status = 'cancelled'))
        RETURNING i.id
      """),
      {"draft": invoice["id"], "c": company, "ids": ids},
    )
  ).all()
  if len(claimed) != len(ids):
    raise LateInterestRefusal("LATE_INTEREST_NOT_CHARGEABLE", {"invoice_ids": ids})

  return {
    "invoice_id": str(invoice["id"]),
    "customer_id": customer["id"],
    "customer_name": customer["name"],
    "currency": currency,
    "total": round_ore(invoice["total"]),
    "invoice_ids": ids,
  }
