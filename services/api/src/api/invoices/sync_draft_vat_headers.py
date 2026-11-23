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
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.vat_rules import derive_invoice_vat_header, resolve_invoice_vat_rules
from api.money import to_double


async def sync_draft_vat_headers_for_customer(session: AsyncSession, company_id: UUID | str, customer_id: UUID | str) -> int:
  try:
    async with session.begin_nested():
      customer = (
        (
          await session.execute(
            text("""
              SELECT id::text AS id, customer_type, vat_number, vat_number_validated, country FROM customers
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
            text("""
              SELECT i.id::text AS id, i.vat_treatment, i.moms_ruta, i.reverse_charge_text, i.vat_treatment_override, i.delivery_country,
                     coalesce((SELECT jsonb_agg(jsonb_build_object('vat_rate', ii.vat_rate, 'line_type', ii.line_type) ORDER BY ii.sort_order, ii.id)
                               FROM invoice_items ii WHERE ii.invoice_id = i.id), '[]'::jsonb) AS items
              FROM invoices i
              WHERE i.company_id = CAST(:c AS uuid) AND i.customer_id = CAST(:cust AS uuid) AND i.status = 'draft'
                AND i.credited_invoice_id IS NULL AND i.is_self_billed = false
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
      except Exception:  # noqa: S112 (the TS counted only the writes that answered without an error)
        continue
      updated += 1
    return updated
  except Exception:
    return 0
