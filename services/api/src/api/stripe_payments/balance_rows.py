"""One Stripe balance transaction as its rows in the transactions inbox (the mapping half of
src/extensions/general/stripe/lib/transaction-sync.ts; the feed that reads them is api.stripe_payments.transaction_sync).

Row model: every balance transaction gives a main row for its gross amount, plus a negative fee row when Stripe deducted a fee.
The feed then sums to Stripe's actual balance movements (+gross -fee per charge, -net per payout), which is what makes the cash
account reconcile against the real Stripe balance.

Managed Payments: on a sale Stripe made as the seller to the end customer ("Sold through Link"), Stripe collects the end
customer's VAT or sales tax, pays it on itself, and counts it inside the transaction's fee (fee_details type `withheld_tax`). That
tax gets a row of its own, and the fee row keeps only Stripe's fees; the rows still sum to the balance movement. How such a sale is
booked is not decided here.

A balance transaction is the Python SDK's object, read by attribute; one it does not carry reads as None."""

import re
from datetime import UTC, datetime
from typing import Any

from api.common.dates import today_iso_stockholm
from api.common.shared_types import RawTransaction, TransactionMethod
from api.common.zod import js_trim
from api.money import round_ore
from api.stripe_payments.connect import dig

STRIPE_LEDGER_CURRENCY = "SEK"
"""Currency of the Stripe balance cash account on 1686. A cash account has exactly one, and Stripe gives no kronor value for a
balance transaction in another: such a row could never be booked there, so the feed leaves it out (accounted#58 P1.10)."""
STRIPE_IMPORT_SOURCE = "stripe"
"""transactions.import_source for Stripe feed rows."""

_COUNTRY = re.compile(r"[A-Z]{2}")


# STORED-KEY FORMATS. These are persisted to transactions.external_id and dedup compares stored ids byte for byte. Changing a
# template silently orphans every prior row and re-imports the whole feed on the next sync: any change MUST ship a coordinated
# backfill. Locked by the frozen-format tests.
def stripe_external_id(stripe_account_id: str, balance_txn_id: str) -> str:
  return f"stripe_{stripe_account_id}_{balance_txn_id}"


def stripe_fee_external_id(stripe_account_id: str, balance_txn_id: str) -> str:
  """Fee-split row id for a balance transaction."""
  return f"stripe_{stripe_account_id}_{balance_txn_id}_fee"


def stripe_withheld_tax_external_id(stripe_account_id: str, balance_txn_id: str) -> str:
  """Row id for the tax Stripe withheld on a Managed Payments sale."""
  return f"stripe_{stripe_account_id}_{balance_txn_id}_withheld_tax"


def swedish_day(epoch_seconds: float) -> str:
  """The Swedish calendar day of a Stripe timestamp. The verifikation carries the date of the affärshändelse (BFL 5 kap 7 §), which
  for a Swedish company is the Swedish day: a payment at 00:30 in Stockholm belongs to that day, not to the UTC day before it."""
  return today_iso_stockholm(datetime.fromtimestamp(epoch_seconds, UTC))


def is_ledger_currency(txn: Any) -> bool:
  """Whether a balance transaction can land on the SEK cash account on 1686."""
  return txn.currency.upper() == STRIPE_LEDGER_CURRENCY


def _source_id(source: Any) -> str | None:
  """The id of an expandable Stripe reference: the id itself, or the expanded object's."""
  if not source:
    return None
  return source if isinstance(source, str) else source.id


def _charge_of(txn: Any) -> Any | None:
  """Expanded charge behind a charge/payment balance transaction, if present."""
  source = dig(txn, "source")
  return source if dig(source, "object") == "charge" else None


def withheld_tax_of(txn: Any) -> int:
  """The tax Stripe withheld inside a balance transaction's fee, in Stripe's minor unit; 0 on every transaction but a Managed
  Payments sale. Only details in the transaction's own currency count, so the split rows always sum to the balance movement."""
  currency = txn.currency.lower()
  return sum(d.amount for d in dig(txn, "fee_details") or [] if d.type == "withheld_tax" and d.currency.lower() == currency)


def payment_intent_id_of(txn: Any) -> str | None:
  """The PaymentIntent behind a sale or a refund on the balance, from the expanded source. None on every other transaction, and on a
  charge made without one."""
  source = dig(txn, "source")
  return _source_id(dig(source, "payment_intent")) if dig(source, "object") in ("charge", "refund") else None


def _country_code(value: str | None) -> str | None:
  """An ISO 3166-1 alpha-2 code as Stripe states it, upper case; None for anything else."""
  code = js_trim(value or "").upper()
  return code if _COUNTRY.fullmatch(code) else None


def _describe(txn: Any) -> str:
  """Swedish-first display title per balance-transaction type. Deterministic from immutable Stripe data, so the same transaction always
  derives the same description: the content-dedup bridge keys off it, so never reword."""
  description = dig(txn, "description")
  match txn.type:
    case "charge" | "payment":
      charge = _charge_of(txn)
      name, note = dig(charge, "billing_details", "name"), dig(charge, "description")
      detail = js_trim(name or "") or js_trim(note or "") or _source_id(dig(txn, "source"))
      return f"Stripe-betalning {detail}" if detail else "Stripe-betalning"
    case "refund" | "payment_refund" | "payment_failure_refund":
      return "Stripe-återbetalning"
    case "adjustment":
      # Disputes surface as adjustments; the reporting_category tells them apart.
      if dig(txn, "reporting_category") == "dispute":
        return "Stripe-tvist"
      return f"Stripe-justering: {description}" if description else "Stripe-justering"
    case "payout":
      # Carries the po_ id so the row reads as the same event as the bank deposit of that payout.
      return f"Stripe-utbetalning {_source_id(dig(txn, 'source')) or txn.id}"
    case _:
      return f"Stripe: {description}" if description else f"Stripe {txn.type}"


def _method_of(txn: Any) -> TransactionMethod | None:
  """Payment rail per balance-transaction type: Stripe's `type` is a structured discriminator, so the feed sets transaction_method
  instead of letting the ingest guess from the description. None (unclassified) for an unknown type."""
  match txn.type:
    case "charge" | "payment" | "refund" | "payment_refund" | "payment_failure_refund":
      return "card"
    case "payout":
      return "transfer"
    case "stripe_fee" | "stripe_fx_fee" | "tax":
      return "fee"
    case "adjustment":
      return "adjustment"
    case _:
      return None


def map_balance_transaction(stripe_account_id: str, txn: Any, *, managed_payments: bool = False, keep_fee_whole: bool = False) -> list[RawTransaction]:
  """Map one balance transaction to its feed row(s): a main row for the gross amount, a negative row when Stripe deducted a fee of its
  own, and a negative row for the tax Stripe withheld inside that fee. Dates use `created` (when the money moved: the economic event),
  NOT `available_on` (Stripe's settlement schedule, days later).

  `managed_payments` marks every row of a sale Stripe made as the seller (the sync reads it off the PaymentIntent). `keep_fee_whole`
  maps a transaction whose fee row was stored, tax inside, before the feed split the tax out: a tax row beside that fee row would count
  the tax twice."""
  description = _describe(txn)
  charge = _charge_of(txn)

  def row(text: str, minor: int, external_id: str, method: TransactionMethod | None) -> RawTransaction:
    mapped: RawTransaction = {
      "date": swedish_day(txn.created),
      "currency": txn.currency.upper(),
      "import_source": STRIPE_IMPORT_SOURCE,
      "description": text,
      "amount": round_ore(minor / 100),
      "external_id": external_id,
      "transaction_method": method,
    }
    if managed_payments:
      mapped["stripe_managed_payments"] = True
    return mapped

  main = row(description, txn.amount, stripe_external_id(stripe_account_id, txn.id), _method_of(txn))
  # The buyer's two countries, kept apart, never folded into one: they can differ, and the moms of the sale needs to see when they do.
  main["billing_country"] = _country_code(dig(charge, "billing_details", "address", "country"))
  main["card_country"] = _country_code(dig(charge, "payment_method_details", "card", "country"))

  rows = [main]
  withheld = 0 if keep_fee_whole else withheld_tax_of(txn)
  # Stripe's own fees: the fee less the tax it withheld inside it.
  if fee := txn.fee - withheld:
    rows.append(row(f"Stripe-avgift ({description})", -fee, stripe_fee_external_id(stripe_account_id, txn.id), "fee"))
  if withheld:
    rows.append(row(f"Moms som Stripe redovisar ({description})", -withheld, stripe_withheld_tax_external_id(stripe_account_id, txn.id), "fee"))
  return rows
