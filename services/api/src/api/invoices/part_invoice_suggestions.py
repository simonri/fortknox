"""The invoice behind each part of a Bankgirot split (port of src/lib/invoices/part-invoice-suggestions.ts, ported ahead by
banking.delta.18, whose ingest stores the splits).

Resolves each part against the company's open invoices so the person (or an agent) can settle all of them in one go through the
batch allocation. A suggestion books nothing. Which references identify a customer invoice is api.invoices.ocr_keys' rule; a
supplier invoice is identified by its payment reference (OCR) and the supplier's own invoice number, and a payee account names the
supplier through its bankgiro or plusgiro. Pure: ingest loads the pools once per batch.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.invoices.duplicate_guard_currency import normalize_currency_code
from api.invoices.duplicate_payment_guard import normalize_ocr_reference
from api.invoices.ocr_keys import invoices_named_by_reference
from api.money import to_double
from api.transactions.external_id import amount_to_ore
from api.transactions.part_suggestions import PartSuggestion

type _Invoice = Mapping[str, Any]
type _Hit = tuple[_Invoice, str]

_SPACES = js_re(r"\s+")


def _alnum(value: str | None) -> str:
  """Letters and digits only, upper case: how a supplier's invoice number is compared."""
  return re.sub(r"[^0-9A-Za-z]", "", value or "").upper()


def _name_key(value: str | None) -> str:
  """Lower case, one space between words: how a counterparty name is compared."""
  return _SPACES.sub(" ", js_trim(value or "").lower())


def _remaining(invoice: _Invoice) -> float:
  remaining = invoice.get("remaining_amount")
  value = remaining if remaining is not None else invoice.get("total")
  return to_double(value if value is not None else 0)


def _same_ore(a: float, b: float) -> bool:
  return amount_to_ore(a) == amount_to_ore(b)


def _pick_named(candidates: Sequence[_Invoice], part_amount: float) -> _Invoice | None:
  """The candidate the amount settles exactly, else the first one it pays in part: a partial payment is accepted only because the
  payer named the invoice."""
  exact = next((c for c in candidates if _same_ore(part_amount, _remaining(c))), None)
  if exact is not None:
    return exact
  return next((c for c in candidates if _remaining(c) > 0 and amount_to_ore(part_amount) < amount_to_ore(_remaining(c))), None)


def _pick_only_exact(candidates: Sequence[_Invoice], part_amount: float) -> _Invoice | None:
  """Exactly one candidate the amount settles; two of them leave the person to pick."""
  exact = [c for c in candidates if _same_ore(part_amount, _remaining(c))]
  return exact[0] if len(exact) == 1 else None


def _open_to(part: Mapping[str, Any], taken: set[str]) -> Callable[[_Invoice], bool]:
  currency = normalize_currency_code(part.get("currency"))
  return lambda invoice: str(invoice["id"]) not in taken and normalize_currency_code(invoice.get("currency")) == currency and _remaining(invoice) > 0


def _customer_part(part: Mapping[str, Any], pool: Sequence[_Invoice], taken: set[str]) -> _Hit | None:
  part_amount = abs(to_double(part["amount"]))
  if part_amount == 0:
    return None
  is_open = _open_to(part, taken)
  open_ = [invoice for invoice in pool if is_open(invoice)]
  if not open_:
    return None

  # What a reference names is read over the whole pool and only then narrowed to the invoices still open to this part: a reference
  # naming an invoice another part already took must not fall through to a weaker reading of the same digits.
  def named_open(references: str | Sequence[str]) -> list[_Invoice]:
    return [invoice for invoice in invoices_named_by_reference(pool, references) if is_open(invoice)]

  # 1. The OCR or invoice number the payer typed as the reference.
  reference = normalize_ocr_reference(part.get("reference"))
  if reference and (pick := _pick_named(named_open(reference), part_amount)):
    return pick, "ocr_exact"

  # 2. The invoice numbers the payer listed.
  numbers = [n for n in map(normalize_ocr_reference, part.get("invoice_numbers") or []) if n]
  if numbers and (pick := _pick_named(named_open(numbers), part_amount)):
    return pick, "invoice_number"

  # 3. The payer's one open invoice for exactly this amount.
  org_number = normalize_ocr_reference(part.get("counterparty_org_number"))
  name = _name_key(part.get("counterparty_name"))

  def of_payer(invoice: _Invoice) -> bool:
    customer = invoice.get("customer")
    if not customer:
      return False
    if org_number and normalize_ocr_reference(customer.get("org_number")) == org_number:
      return True
    return bool(name) and _name_key(customer.get("name")) == name

  pick = _pick_only_exact([invoice for invoice in open_ if of_payer(invoice)], part_amount)
  return (pick, "amount_only") if pick else None


def _supplier_part(part: Mapping[str, Any], pool: Sequence[_Invoice], taken: set[str]) -> _Hit | None:
  part_amount = abs(to_double(part["amount"]))
  if part_amount == 0:
    return None
  is_open = _open_to(part, taken)
  open_ = [invoice for invoice in pool if is_open(invoice)]
  if not open_:
    return None

  # 1. The payment reference (OCR) the invoice asked for.
  reference = normalize_ocr_reference(part.get("reference"))
  if reference and (pick := _pick_named([i for i in open_ if normalize_ocr_reference(i.get("payment_reference")) == reference], part_amount)):
    return pick, "ocr_exact"

  # 2. The supplier's own invoice number.
  numbers = [n for n in map(_alnum, part.get("invoice_numbers") or []) if n]
  if numbers and (pick := _pick_named([i for i in open_ if _alnum(i.get("supplier_invoice_number")) in numbers], part_amount)):
    return pick, "invoice_number"

  # 3. The payee's one open invoice for exactly this amount: the supplier whose bankgiro or plusgiro the part was paid to (or the
  # invoice's own stated payee), else the organisationsnummer, else the name.
  account = normalize_ocr_reference(part.get("counterparty_account"))
  org_number = normalize_ocr_reference(part.get("counterparty_org_number"))
  name = _name_key(part.get("counterparty_name"))

  def of_payee(invoice: _Invoice) -> bool:
    supplier = invoice.get("supplier") or {}
    if account:
      accounts = (supplier.get("bankgiro"), supplier.get("plusgiro"), invoice.get("payee_bankgiro"), invoice.get("payee_plusgiro"))
      if account in map(normalize_ocr_reference, accounts):
        return True
    if not supplier:
      return False
    if org_number and normalize_ocr_reference(supplier.get("org_number")) == org_number:
      return True
    return bool(name) and _name_key(supplier.get("name")) == name

  pick = _pick_only_exact([invoice for invoice in open_ if of_payee(invoice)], part_amount)
  return (pick, "amount_only") if pick else None


def _sign(value: float) -> int:
  return (value > 0) - (value < 0)


def suggest_part_invoices(input_: Mapping[str, Any]) -> list[PartSuggestion]:
  """suggestPartInvoices: one suggestion per part, in the parts' order. A deposit (parentAmount > 0) resolves against the open
  customer invoices, a payout against the open supplier invoices; an invoice is suggested to at most one part of the row, never
  to a part in another currency, and never to a part signed against the row (a deduction: it pays no invoice).

  `input_`: {parentAmount, parts, customerInvoices, supplierInvoices, excludeInvoiceIds?}."""
  taken = {str(i) for i in input_.get("excludeInvoiceIds") or ()}
  parent = _sign(to_double(input_["parentAmount"]))
  suggestions: list[PartSuggestion] = []
  for index, part in enumerate(input_["parts"]):
    hit: _Hit | None = None
    if parent != 0 and _sign(to_double(part["amount"])) == parent:
      hit = _customer_part(part, input_["customerInvoices"], taken) if parent > 0 else _supplier_part(part, input_["supplierInvoices"], taken)
    invoice_id = str(hit[0]["id"]) if hit else None
    if invoice_id:
      taken.add(invoice_id)
    suggestions.append(
      {
        "seq": index + 1,
        "suggested_invoice_id": invoice_id if parent > 0 else None,
        "suggested_supplier_invoice_id": invoice_id if parent < 0 else None,
        "suggestion_reason": hit[1] if hit else None,
      }
    )
  return suggestions
