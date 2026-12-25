"""Move one supplier-invoice line to another account, the way a category chip works on a transaction: port of
src/lib/supplier-invoices/item-account.ts (ported early by purchasing.api.01 for PATCH
/supplier-invoices/{id}/items/{itemId}).

Only while the invoice is unsettled. An unbooked invoice only changes the item row; a posted registration verifikat is
corrected inside the same verifikat through the inline rättelse (strike_journal_entry_lines), which refuses anything
outside an open, unlocked period (BFL 5 kap 5 §). The item row is updated first and reverted when the correction is
refused. The moved cost keeps its dimensions bag, and a foreign-currency line moves the kronor the registration booked
(refused without a stored rate). A dry run plans and previews; it writes nothing.
"""

from collections.abc import Mapping
from typing import Any

from api.accounts import account_backfill
from api.accounts.ops import attempt, db_message
from api.bookkeeping import chart_vat_treatments, journal_entry_corrections
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_row
from api.bookkeeping.supplier_invoice_entries import SupplierInvoiceFxRateMissingError, to_sek_or_throw
from api.dimensions.resolver import coerce_dimensions_bag, dimensions_bag_key, merge_dimension_bags, normalize_line_dimensions
from api.money import round_ore, to_double
from api.supplier_invoices.create import reverse_charge_account_refusal
from api.supplier_invoices.lifecycle import is_unsettled_supplier_invoice_status

type LineDimensions = dict[str, str]


def _r(value: float) -> float:
  return to_double(round_ore(value))


def _bag_of(line: Mapping[str, Any]) -> LineDimensions:
  return normalize_line_dimensions({"dimensions": line.get("dimensions")})


def _contains_bag(bag: LineDimensions, subset: LineDimensions) -> bool:
  return all(bag.get(dim_no) == code for dim_no, code in subset.items())


def booked_item_dimensions(invoice_default: Any, item_dimensions: Any) -> LineDimensions:
  """The bag the registration verifikat booked an item's cost with: the item's own bag over the invoice's
  default_dimensions."""
  return merge_dimension_bags(coerce_dimensions_bag(invoice_default), item_dimensions) or {}


def plan_account_move(
  lines: list[dict[str, Any]],
  old_account: str,
  new_account: str,
  item_amount: float,
  description: str,
  item_dimensions: LineDimensions | None = None,
) -> dict[str, Any] | None:
  """The inline correction that moves one item's cost from its old account to the new one: an exact line is replaced
  one-for-one, an aggregate line is split so the old account keeps the rest. None when nothing matches the item or it
  cannot tell which lines are the item's."""
  amount = _r(abs(item_amount))
  if amount == 0:
    return None
  debit_side = item_amount > 0
  on_old = [line for line in lines if line["account_number"] == old_account]

  def line_for(account: str, signed: float, text: str | None, bag: LineDimensions) -> dict[str, Any]:
    out: dict[str, Any] = {
      "account_number": account,
      "debit_amount": _r(signed) if signed > 0 else 0,
      "credit_amount": _r(-signed) if signed < 0 else 0,
      "line_description": text,
    }
    if bag:
      out["dimensions"] = bag
    return out

  def is_exact(line: Mapping[str, Any]) -> bool:
    return _r(to_double(line["debit_amount"] if debit_side else line["credit_amount"])) == amount

  def one_bag(group: list[dict[str, Any]]) -> bool:
    return len({dimensions_bag_key(_bag_of(line)) for line in group}) == 1

  item = normalize_line_dimensions({"dimensions": item_dimensions or {}})
  tiers = [
    lambda bag: dimensions_bag_key(bag) == dimensions_bag_key(item),
    lambda bag: _contains_bag(bag, item),
    lambda bag: True,
  ]
  for matches in tiers:
    hits = [line for line in on_old if matches(_bag_of(line))]
    if not hits:
      continue
    exact = [line for line in hits if is_exact(line)]
    if exact:
      if not one_bag(exact):
        return None
      struck = exact[0]
      return {"strike": [str(struck["id"])], "add": [line_for(new_account, item_amount, struck.get("line_description") or description, _bag_of(struck))]}
    if not one_bag(hits):
      return None
    bag = _bag_of(hits[0])
    acc = 0.0
    for line in hits:
      acc += to_double(line.get("debit_amount") or 0) - to_double(line.get("credit_amount") or 0)
    net = _r(acc)
    rest = _r(net - item_amount)
    add = [line_for(new_account, item_amount, description, bag)]
    if rest != 0:
      add.insert(0, line_for(old_account, rest, hits[0].get("line_description"), bag))
    return {"strike": [str(line["id"]) for line in hits], "add": add}
  return None


def _to_rattelse_lines(add: list[dict[str, Any]]) -> list[dict[str, Any]]:
  out = []
  for line in add:
    row: dict[str, Any] = {"account_number": line["account_number"], "debit_amount": line["debit_amount"], "credit_amount": line["credit_amount"]}
    if line.get("line_description") is not None:
      row["line_description"] = line["line_description"]
    row["dimensions"] = line.get("dimensions") or {}
    out.append(row)
  return out


async def _plan_for_entry(
  ctx: OperationContext, entry_id: str, row: Mapping[str, Any], account_number: str, item_dimensions: LineDimensions, booked_sek: float
) -> dict[str, Any] | OperationOutcome:
  lines = await attempt(
    ctx.session,
    "SELECT id, account_number, debit_amount, credit_amount, line_description, dimensions FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid)",
    {"id": entry_id},
  )
  if lines.error is not None:
    ctx.log.error("supplier invoice item move: reading the verifikat lines failed", error=db_message(lines.error), entryId=entry_id)
    return OperationOutcome(ok=False, code="SI_ITEM_ACCOUNT_UPDATE_FAILED")
  plan = plan_account_move([pg_row(r) for r in lines.rows], row["account_number"], account_number, booked_sek, row["description"], item_dimensions)
  if plan is None:
    return OperationOutcome(ok=False, code="SI_ITEM_ACCOUNT_NO_MATCHING_LINE", details={"journal_entry_id": entry_id, "account_number": row["account_number"]})
  return plan


async def move_supplier_invoice_item_account(
  ctx: OperationContext, supplier_invoice_id: str, item_id: str, account_number: str, *, dry_run: bool = False
) -> OperationOutcome:
  company = str(ctx.company_id)
  found = await attempt(
    ctx.session,
    """SELECT id, status, registration_journal_entry_id, default_dimensions, currency, exchange_rate, reverse_charge
         FROM supplier_invoices WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)""",
    {"id": supplier_invoice_id, "c": company},
  )
  if found.first is None:
    return OperationOutcome(ok=False, code="SI_NOT_FOUND")
  inv = pg_row(found.first)
  if not is_unsettled_supplier_invoice_status(inv["status"]):
    return OperationOutcome(ok=False, code="SI_ITEM_ACCOUNT_SETTLED", details={"currentStatus": inv["status"]})

  # The item is scoped to the invoice checked against the company above.
  item_result = await attempt(
    ctx.session,
    """SELECT id, account_number, line_total, description, dimensions FROM supplier_invoice_items
        WHERE id = CAST(CAST(:id AS text) AS uuid) AND supplier_invoice_id = CAST(:si AS uuid)""",
    {"id": item_id, "si": supplier_invoice_id},
  )
  if item_result.first is None:
    return OperationOutcome(ok=False, code="SI_ITEM_NOT_FOUND")
  row = pg_row(item_result.first)

  if row["account_number"] == account_number:
    if dry_run:
      return OperationOutcome(
        ok=True,
        dry_run=True,
        preview={
          "supplier_invoice_id": supplier_invoice_id,
          "supplier_invoice_item_id": item_id,
          "old_account": row["account_number"],
          "new_account": account_number,
          "changed": False,
          "will": "change nothing: the line is already on that account",
        },
      )
    return OperationOutcome(ok=True, data={"changed": False})

  # A reverse-charge line cannot move onto an account with a box of its own: the basis pair beside it would declare the
  # purchase twice. Refused as at registration.
  reverse_charge = inv.get("reverse_charge") is True
  account_refusal = reverse_charge_account_refusal(
    reverse_charge,
    [{"account_number": account_number}],
    await chart_vat_treatments.fetch_chart_vat_treatments(ctx.session, ctx.company_id) if reverse_charge else None,
  )
  if account_refusal is not None:
    details = {**account_refusal.details, "field": "account_number", "supplier_invoice_item_id": item_id}
    return OperationOutcome(ok=False, code=account_refusal.code, details=details)

  entry_id = str(inv["registration_journal_entry_id"]) if inv.get("registration_journal_entry_id") else None
  item_dimensions = booked_item_dimensions(inv.get("default_dimensions"), row.get("dimensions"))

  # The SEK amount the registration verifikat booked for this line, at the invoice's stored rate.
  booked_sek = to_double(row["line_total"])
  if entry_id:
    try:
      booked_sek = to_sek_or_throw(to_double(row["line_total"]), inv.get("currency") or "SEK", inv.get("exchange_rate"))
    except SupplierInvoiceFxRateMissingError:
      return OperationOutcome(ok=False, code="SI_ITEM_ACCOUNT_FX_RATE_UNKNOWN", details={"journal_entry_id": entry_id, "currency": inv.get("currency")})

  if dry_run:
    base = {
      "supplier_invoice_id": supplier_invoice_id,
      "supplier_invoice_item_id": item_id,
      "old_account": row["account_number"],
      "new_account": account_number,
      "amount": round_ore(row["line_total"]),
      # The amount is in the invoice's own currency.
      "currency": inv.get("currency") or "SEK",
      "changed": True,
    }
    if not entry_id:
      return OperationOutcome(ok=True, dry_run=True, preview={**base, "corrects_verifikat": False, "will": "move the line; the invoice has no verifikat yet"})
    planned = await _plan_for_entry(ctx, entry_id, row, account_number, item_dimensions, booked_sek)
    if isinstance(planned, OperationOutcome):
      return planned
    rattelse_lines = _to_rattelse_lines(planned["add"])
    rattelse = await journal_entry_corrections.strike_journal_entry_lines(
      ctx, entry_id, {"strike_line_ids": planned["strike"], "lines": rattelse_lines}, dry_run=True
    )
    if not rattelse.ok:
      return rattelse
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        **base,
        "corrects_verifikat": True,
        "journal_entry_id": entry_id,
        "amount_sek": round_ore(booked_sek),
        "dimensions": rattelse_lines[-1]["dimensions"] if rattelse_lines else {},
        "rattelse": rattelse.preview if rattelse.dry_run else None,
        "will": "move the line and correct the registration verifikat inside the same verifikat (inline rättelse, logged with who and when)",
      },
    )

  await account_backfill.backfill_standard_bas_accounts(ctx.session, ctx.company_id, ctx.user_id, [account_number])
  updated = await attempt(
    ctx.session,
    "UPDATE supplier_invoice_items SET account_number = :a WHERE id = CAST(:id AS uuid) AND supplier_invoice_id = CAST(:si AS uuid) RETURNING id",
    {"a": account_number, "id": item_id, "si": supplier_invoice_id},
  )
  if updated.error is not None or not updated.rows:
    ctx.log.warning("supplier invoice item account update refused", itemId=item_id, message=db_message(updated.error) if updated.error else None)
    return OperationOutcome(ok=False, code="SI_ITEM_ACCOUNT_UPDATE_FAILED")
  if not entry_id:
    return OperationOutcome(ok=True, data={"changed": True, "corrected": False})

  async def revert() -> None:
    await attempt(
      ctx.session,
      "UPDATE supplier_invoice_items SET account_number = :a WHERE id = CAST(:id AS uuid) AND supplier_invoice_id = CAST(:si AS uuid)",
      {"a": row["account_number"], "id": item_id, "si": supplier_invoice_id},
    )

  planned = await _plan_for_entry(ctx, entry_id, row, account_number, item_dimensions, booked_sek)
  if isinstance(planned, OperationOutcome):
    await revert()
    return planned
  corrected = await journal_entry_corrections.strike_journal_entry_lines(
    ctx, entry_id, {"strike_line_ids": planned["strike"], "lines": _to_rattelse_lines(planned["add"])}
  )
  if not corrected.ok:
    await revert()
    return corrected
  return OperationOutcome(ok=True, data={"changed": True, "corrected": True})
