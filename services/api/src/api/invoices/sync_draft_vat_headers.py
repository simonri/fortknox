"""src/lib/invoices/sync-draft-vat-headers.ts (invoicing.api.13): re-derive the VAT header (treatment, ruta, statutory
notice) of a customer's open drafts from the customer as it is now.

The header is written from the customer when a draft is created or edited. A draft is not an issued document yet, so
when the customer changes under it (typically a VIES check that passes after the draft was made) the draft follows:
otherwise it keeps "25 %" on the page and, once sent, books a 0 % line as momsfri instead of reverse charge.

Only the header moves; line rates and amounts are the user's. Credit notes follow the invoice they credit and
self-billed rows are the counterparty's document, so neither is touched; issued invoices never are. A draft that
states its own treatment (#2906: vat_treatment_override, delivery_country) is re-decided from that statement and the
customer; when the customer no longer supports it, the draft falls back to the customer's treatment and the statement
is cleared with it.

Best effort: answers the number of drafts updated and never raises, so a customer write that already succeeded is not
reported as failed. Every statement runs in its own savepoint, so a refused one leaves the caller's transaction usable.

sync_draft_vat_headers_for_changed_customers is the same sync for the writers that change many customers at once (the
register import and its undo).
"""

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.vat_rules import derive_invoice_vat_header, resolve_invoice_vat_rules
from api.money import to_double

# The customer fields an invoice's VAT header is derived from (resolve_invoice_vat_rules). A write that changes one of
# them moves the header of that customer's open drafts.
DRAFT_VAT_CUSTOMER_FIELDS = ("customer_type", "vat_number", "vat_number_validated", "country")

# The invoices whose VAT header follows their customer: open drafts that are neither a credit note (it follows the invoice
# it credits) nor self-billed (the counterparty's document). The caller adds the customer filter.
_FOLLOWING_DRAFTS = "i.company_id = CAST(:c AS uuid) AND i.status = 'draft' AND i.credited_invoice_id IS NULL AND i.is_self_billed = false"


async def sync_draft_vat_headers_for_customer(session: AsyncSession, company_id: UUID | str, customer_id: UUID | str) -> int:
  try:
    async with session.begin_nested():
      customer = (
        (
          await session.execute(
            text(f"""
              SELECT id::text AS id, {", ".join(DRAFT_VAT_CUSTOMER_FIELDS)} FROM customers
              WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
            """),
            {"id": str(customer_id), "c": str(company_id)},
          )
        )
        .mappings()
        .one_or_none()
      )
    if customer is None:
      return 0

    async with session.begin_nested():
      drafts = (
        (
          await session.execute(
            text(f"""
              SELECT i.id::text AS id, i.vat_treatment, i.moms_ruta, i.reverse_charge_text, i.vat_treatment_override, i.delivery_country,
                     coalesce((SELECT jsonb_agg(jsonb_build_object('vat_rate', ii.vat_rate, 'line_type', ii.line_type) ORDER BY ii.sort_order, ii.id)
                               FROM invoice_items ii WHERE ii.invoice_id = i.id), '[]'::jsonb) AS items
              FROM invoices i
              WHERE {_FOLLOWING_DRAFTS} AND i.customer_id = CAST(:cust AS uuid)
            """),
            {"c": str(company_id), "cust": str(customer_id)},
          )
        )
        .mappings()
        .all()
      )
    if not drafts:
      return 0

    async with session.begin_nested():
      vat_registered_value = (
        await session.execute(text("SELECT vat_registered FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": str(company_id)})
      ).scalar_one_or_none()
    vat_registered = vat_registered_value is not False

    current = dict(customer)
    customer_default = resolve_invoice_vat_rules(current)

    updated = 0
    for draft in drafts:
      line_rates = list(
        dict.fromkeys(
          to_double(item["vat_rate"]) if item.get("vat_rate") is not None else 0.0 for item in (draft["items"] or []) if item.get("line_type") != "text"
        )
      )
      stated = draft["vat_treatment_override"] is not None or draft["delivery_country"] is not None
      resolved = (
        resolve_invoice_vat_rules(current, {"vat_treatment": draft["vat_treatment_override"], "delivery_country": draft["delivery_country"]})
        if stated
        else customer_default
      )
      fallback = not resolved.ok
      rules = resolved.rules if resolved.ok else customer_default.rules if customer_default.ok else None
      if rules is None:
        continue
      header = derive_invoice_vat_header(rules, line_rates, vat_registered=vat_registered)
      if (
        not fallback
        and header["vat_treatment"] == draft["vat_treatment"]
        and header["moms_ruta"] == draft["moms_ruta"]
        and header["reverse_charge_text"] == draft["reverse_charge_text"]
      ):
        continue
      update: dict[str, Any] = {**header, "vat_treatment_override": None, "delivery_country": None} if fallback else dict(header)
      # status = 'draft' again in the filter: a draft issued between the read and this write keeps the header it was
      # issued with.
      try:
        async with session.begin_nested():
          await session.execute(
            text(f"""
              UPDATE invoices SET {", ".join(f"{column} = :{column}" for column in update)}
              WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'draft'
            """),
            {**update, "id": draft["id"], "c": str(company_id)},
          )
      except Exception:
        continue
      updated += 1
    return updated
  except Exception:
    return 0


# Customer ids per drafts lookup.
_DRAFT_LOOKUP_ID_SLICE = 200


async def _customers_with_following_drafts(session: AsyncSession, company_id: UUID | str, customer_ids: list[str]) -> set[str]:
  """Of `customer_ids`, the ones with at least one draft that follows its customer. On a failed read, all of them: not
  knowing only costs reads, as each customer's own sync then reads its drafts."""
  try:
    async with session.begin_nested():
      found = await session.execute(
        text(f"SELECT DISTINCT i.customer_id::text FROM invoices i WHERE {_FOLLOWING_DRAFTS} AND i.customer_id = ANY(CAST(:ids AS uuid[]))"),
        {"c": str(company_id), "ids": customer_ids},
      )
      return set(found.scalars())
  except Exception:
    return set(customer_ids)


@dataclass(frozen=True, slots=True)
class ChangedCustomer:
  """A customer a bulk write changed: the fields it changed, as they were `before`."""

  id: str
  before: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class ChangedCustomersDraftSync:
  """`updated`: drafts whose header was re-derived. `unsynced`: the changes the deadline stopped before; nothing was
  written for them, and passing them again (with no deadline) finishes the sync."""

  updated: int
  unsynced: list[ChangedCustomer] = field(default_factory=list)


def _now() -> float:
  return time.time()


async def sync_draft_vat_headers_for_changed_customers(
  session: AsyncSession, company_id: UUID | str, changes: Sequence[ChangedCustomer], *, deadline: float | None = None
) -> ChangedCustomersDraftSync:
  """sync_draft_vat_headers_for_customer for every customer a bulk write changed, for the writers that do not pass through
  the customer update, which syncs on its own. Best effort, like the single sync.

  A customer whose change touched none of DRAFT_VAT_CUSTOMER_FIELDS is skipped without a read. For the rest, one drafts
  lookup per slice of ids finds the customers that have a draft at all, and only those are synced.

  With `deadline` (epoch seconds, as time.time()), nothing new is started once it has passed: the changes not done yet come
  back in `unsynced`, so the caller can first do what must not wait for the sync and then finish it."""

  def past_deadline() -> bool:
    return deadline is not None and _now() >= deadline

  vat_changes = [change for change in changes if any(name in change.before for name in DRAFT_VAT_CUSTOMER_FIELDS)]

  with_drafts: list[ChangedCustomer] = []
  for start in range(0, len(vat_changes), _DRAFT_LOOKUP_ID_SLICE):
    if past_deadline():
      return ChangedCustomersDraftSync(updated=0, unsynced=[*with_drafts, *vat_changes[start:]])
    batch = vat_changes[start : start + _DRAFT_LOOKUP_ID_SLICE]
    ids = await _customers_with_following_drafts(session, company_id, [change.id for change in batch])
    with_drafts.extend(change for change in batch if change.id in ids)

  updated = 0
  for index, change in enumerate(with_drafts):
    if past_deadline():
      return ChangedCustomersDraftSync(updated=updated, unsynced=with_drafts[index:])
    updated += await sync_draft_vat_headers_for_customer(session, company_id, change.id)
  return ChangedCustomersDraftSync(updated=updated)
