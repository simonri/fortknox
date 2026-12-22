"""Whether a supplier's inbox invoices are booked alike often enough to propose a grant: the port of the db_objects
python_service `company_supplier_grant_candidate` (migration 20261018100300) and of its three SQL helpers
(`supplier_invoice_operation_pattern`, `supplier_invoice_operation_unfit`, `grant_item_account_allowed`), which
agent's create_company_grant and claim_company_grant share.

It ran for the service role only: the caller (agent's grant detector) has already settled the company. The jsonb
arguments are parsed with `load_jsonb`, so every number is the Decimal that SQL's numeric read.
"""

import json
import re
from collections.abc import Collection
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ACCOUNT = re.compile(r"[0-9]{4}")
_ORE = Decimal("0.01")
_VAT_TREATMENTS = ("standard_25", "reduced_12", "reduced_6", "reverse_charge", "export", "exempt")
_VAT_RATES = (Decimal(0), Decimal("0.06"), Decimal("0.12"), Decimal("0.25"))
# reverseChargeKindForSupplierType (src/lib/bookkeeping/vat-entries.ts); a type without one never books reverse charge.
_REVERSE_CHARGE_KIND = {"eu_business": "eu_services", "non_eu_business": "non_eu_services", "swedish_business": "domestic_services"}
# What gnubok_create_supplier_invoice_from_inbox stages.
_KNOWN_PARAMS = frozenset(
  (
    "inbox_item_id",
    "supplier_id",
    "document_id",
    "supplier_invoice_number",
    "invoice_date",
    "due_date",
    "currency",
    "exchange_rate",
    "vat_treatment",
    "payment_reference",
    "subtotal",
    "vat_amount",
    "total",
    "notes",
    "items",
    "default_dimensions",
    "mode",
  )
)
_KNOWN_ITEM_FIELDS = frozenset(
  (
    "line_number",
    "description",
    "quantity",
    "unit",
    "unit_price",
    "line_total",
    "account_number",
    "vat_rate",
    "vat_amount",
    "apply_slp",
    "dimensions",
  )
)
_PREVIEW_WARNINGS = ("warning", "payable_recomputed", "line_amounts_interpreted_as", "foreign_vat_in_cost", "exchange_rate_hint")

_BOOKED = text("""
  SELECT CAST(po.params AS text) AS params, CAST(po.preview_data AS text) AS preview_data,
         (SELECT array_agg(DISTINCT l.account_number ORDER BY l.account_number)
            FROM public.journal_entry_lines l WHERE l.journal_entry_id = je.id) AS posted_accounts,
         (SELECT sum(l.credit_amount - l.debit_amount)
            FROM public.journal_entry_lines l WHERE l.journal_entry_id = je.id AND l.account_number = '2440') AS posted_payable
    FROM public.pending_operations po
    -- Through the inbox item, not result_data: the executor links the item before it emits supplier_invoice.registered,
    -- while result_data is written only when the commit finalizes, so the approval that fired the event counts itself.
    JOIN public.invoice_inbox_items ii
      ON ii.id = CASE WHEN po.params->>'inbox_item_id' ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
                      THEN CAST(po.params->>'inbox_item_id' AS uuid) END
     AND ii.company_id = :company_id
    JOIN public.supplier_invoices si
      ON si.id = ii.created_supplier_invoice_id
     AND si.company_id = :company_id
     AND si.supplier_id = :supplier_id
     AND si.status NOT IN ('credited', 'reversed')
     AND NOT EXISTS (SELECT 1 FROM public.supplier_invoices cn
                      WHERE cn.credited_invoice_id = si.id AND cn.is_credit_note AND cn.status <> 'reversed')
    JOIN public.journal_entries je
      ON je.id = si.registration_journal_entry_id AND je.status = 'posted' AND je.committed_at >= po.created_at
   WHERE po.company_id = :company_id
     AND po.operation_type = 'create_supplier_invoice_from_inbox'
     AND po.status IN ('committed', 'committing')
     AND po.params->>'supplier_id' = CAST(CAST(:supplier_id AS uuid) AS text)
     AND po.created_at > now() - make_interval(months => :months)
     AND NOT EXISTS (SELECT 1 FROM public.company_grant_uses u WHERE u.pending_operation_id = po.id)
   ORDER BY po.created_at DESC
   LIMIT :min_count
""")


def load_jsonb(value: str | None) -> Any:
  """A jsonb column's text, numbers as Decimal."""
  return None if value is None else json.loads(value, parse_float=Decimal, parse_int=Decimal)


def _field(value: Any, key: str) -> Any:
  """`value -> key`: None where the key is missing, and for a JSON null (every use below treats them alike)."""
  return value.get(key) if isinstance(value, dict) else None


def _text(value: Any, key: str) -> str | None:
  """`value ->> key`. Objects and arrays never pass the checks here, so their exact text does not matter."""
  found = _field(value, key)
  if found is None or isinstance(found, str):
    return found
  if isinstance(found, bool):
    return "true" if found else "false"
  return format(found, "f") if isinstance(found, Decimal) else json.dumps(found, default=str)


def _number(value: Any, key: str) -> Decimal | None:
  """`(value ->> key)::numeric` where the JSON type is number, else None."""
  found = _field(value, key)
  return found if isinstance(found, Decimal) else None


def _has_any(value: Any, *keys: str) -> bool:
  """`value ?| ARRAY[keys]`: an object's keys, an array's string elements, or a string itself."""
  if isinstance(value, str):
    return value in keys
  return isinstance(value, dict | list) and any(key in value for key in keys)


def grant_item_account_allowed(account: str | None) -> bool:
  """Whether a grant may book an invoice line on the account: 3740 or a cost account, but not representation (607x)
  or personalrepresentation (763x)."""
  if account is None or not _ACCOUNT.fullmatch(account):
    return False
  return account == "3740" or ("4000" <= account <= "7999" and not "6070" <= account <= "6079" and not "7630" <= account <= "7639")


def supplier_invoice_operation_pattern(params: Any, preview: Any, supplier_type: str | None) -> dict[str, Any] | None:
  """What a staged create_supplier_invoice_from_inbox would book (`{supplier_id, invoice_date, vat_treatment,
  reverse_charge_kind, item_lines, amount_sek}`), or None when it can't be read."""
  items = _field(params, "items")
  if params is None or preview is None or not isinstance(items, list) or not items:
    return None
  supplier_id = _text(params, "supplier_id") or ""
  if not _UUID.fullmatch(supplier_id):
    return None
  # The total the approver was shown is the total the commit writes.
  total = _number(params, "total")
  if total is None or total <= 0 or _number(preview, "total") != total:
    return None
  invoice_date = _text(params, "invoice_date") or ""
  if not _ISO_DATE.fullmatch(invoice_date):
    return None
  try:
    date.fromisoformat(invoice_date)
  except ValueError:
    return None

  vat_treatment = _text(params, "vat_treatment")
  if vat_treatment not in _VAT_TREATMENTS:
    return None
  reverse_charge_kind = None
  if vat_treatment == "reverse_charge":
    reverse_charge_kind = _REVERSE_CHARGE_KIND.get(supplier_type or "")
    if reverse_charge_kind is None:
      return None

  item_lines: set[str] = set()
  for item in items:
    account = _text(item, "account_number") or ""
    rate = _number(item, "vat_rate")
    if not _ACCOUNT.fullmatch(account) or _number(item, "line_total") is None or rate not in _VAT_RATES:
      return None
    item_lines.add(f"{account}:{int(rate * 100)}")

  return {
    "supplier_id": supplier_id.lower(),
    "invoice_date": invoice_date,
    "vat_treatment": vat_treatment,
    "reverse_charge_kind": reverse_charge_kind,
    "item_lines": sorted(item_lines),
    "amount_sek": total.quantize(_ORE, rounding=ROUND_HALF_UP),
  }


def supplier_invoice_operation_unfit(params: Any, preview: Any) -> str | None:
  """Why a staged create_supplier_invoice_from_inbox is one no grant covers, or None when it is a plain registration."""
  if not isinstance(params, dict):
    return "pattern_unreadable"
  if _text(params, "mode") == "register_booked":
    return "register_booked"
  if not params.keys() <= _KNOWN_PARAMS:
    return "unsupported_params"
  items = _field(params, "items")
  items = items if isinstance(items, list) else []
  for item in items:
    if not isinstance(item, dict):
      return "pattern_unreadable"
    if not item.keys() <= _KNOWN_ITEM_FIELDS:
      return "unsupported_params"

  if _text(params, "currency") not in (None, "SEK") or _field(params, "exchange_rate") is not None:
    return "foreign_currency"
  if any(bag is not None and bag != {} for bag in (_field(params, "default_dimensions"), *(_field(item, "dimensions") for item in items))):
    return "dimensions"
  if any(_field(item, "apply_slp") is True for item in items):
    return "special_payroll_tax"
  total, subtotal = _number(params, "total"), _number(params, "subtotal")
  if (total is not None and total <= 0) or (subtotal is not None and subtotal < 0):
    return "credit_note"
  if any((line_total := _number(item, "line_total")) is not None and line_total < 0 for item in items):
    return "negative_line"
  if _has_any(preview, "invoice_account", "supplier_payment_details_fill"):
    return "payment_details"
  if _has_any(preview, "payment_reference_reused"):
    return "payment_reference_reused"
  if _has_any(preview, "filed_vat_periods"):
    return "filed_vat_period"
  if _has_any(preview, "compliance_warning"):
    return "payment_details"
  if _has_any(preview, *_PREVIEW_WARNINGS):
    return "preview_warning"
  if not _UUID.fullmatch(_text(params, "document_id") or ""):
    return "underlag_missing"
  return None


def _fits(pattern: dict[str, Any] | None, unfit: str | None, posted_accounts: Collection[str] | None, posted_payable: Decimal | None) -> bool:
  """Whether the posted registration is one a grant could have booked."""
  if pattern is None or unfit is not None or posted_accounts is None or posted_payable is None:
    return False
  accounts = [line.split(":")[0] for line in pattern["item_lines"]]
  return (
    len(posted_accounts) <= 16
    and len(accounts) <= 12
    and all(grant_item_account_allowed(account) and account in posted_accounts for account in accounts)
    and posted_payable.quantize(_ORE, rounding=ROUND_HALF_UP) == pattern["amount_sek"]
  )


async def company_supplier_grant_candidate(
  session: AsyncSession, company_id: UUID, supplier_id: UUID, min_count: int | None = 5, window_months: int | None = 12
) -> dict[str, Any]:
  """`{candidate: true, supplier_id, counterparty_label, pattern, booking_count, max_amount_sek, last_booked}` when the
  supplier's latest `min_count` approved inbox invoices were all booked the same way, else `{candidate: false, reason
  [, booking_count]}`. Amounts are Decimal, ids and dates strings."""
  params = {"company_id": company_id, "supplier_id": supplier_id}
  supplier = (
    await session.execute(text("SELECT name, supplier_type FROM public.suppliers WHERE id = :supplier_id AND company_id = :company_id"), params)
  ).one_or_none()
  if supplier is None:
    return {"candidate": False, "reason": "supplier_not_found"}
  state = (
    await session.execute(
      text("""
        SELECT EXISTS (SELECT 1 FROM public.company_grant_settings s WHERE s.company_id = :company_id AND s.paused) AS paused,
               EXISTS (SELECT 1 FROM public.company_grants g
                        WHERE g.company_id = :company_id AND g.operation_type = 'create_supplier_invoice_from_inbox'
                          AND g.counterparty_key = 'supplier:' || CAST(CAST(:supplier_id AS uuid) AS text) AND g.revoked_at IS NULL) AS has_grant,
               EXISTS (SELECT 1 FROM public.company_settings cs
                        WHERE cs.company_id = :company_id
                          AND (coalesce(cs.accounting_method, 'accrual') <> 'accrual' OR coalesce(cs.defer_invoice_booking, false))) AS books_later
      """),
      params,
    )
  ).one()
  if state.paused:
    return {"candidate": False, "reason": "paused"}
  if state.has_grant:
    return {"candidate": False, "reason": "has_grant"}
  if state.books_later:
    return {"candidate": False, "reason": "registration_not_booked"}

  needed = max(5 if min_count is None else min_count, 2)
  months = max(12 if window_months is None else window_months, 1)
  rows = (await session.execute(_BOOKED, {**params, "months": months, "min_count": needed})).all()
  if len(rows) < needed:
    return {"candidate": False, "reason": "not_enough", "booking_count": len(rows)}

  inconsistent = {"candidate": False, "reason": "not_consistent", "booking_count": len(rows)}
  shared: dict[str, Any] | None = None
  amounts: list[Decimal] = []
  dates: list[str] = []
  for row in rows:
    operation, preview = load_jsonb(row.params), load_jsonb(row.preview_data)
    pattern = supplier_invoice_operation_pattern(operation, preview, supplier.supplier_type)
    if pattern is None or not _fits(pattern, supplier_invoice_operation_unfit(operation, preview), row.posted_accounts, row.posted_payable):
      return inconsistent
    amounts.append(pattern.pop("amount_sek"))
    dates.append(pattern.pop("invoice_date"))
    del pattern["supplier_id"]
    pattern["line_accounts"] = list(row.posted_accounts)
    if shared is not None and pattern != shared:
      return inconsistent
    shared = pattern

  return {
    "candidate": True,
    "supplier_id": str(supplier_id),
    "counterparty_label": (supplier.name.strip(" ") or "Leverantör")[:200],
    "pattern": shared,
    "booking_count": len(rows),
    "max_amount_sek": max(amounts),
    "last_booked": max(dates),
  }
