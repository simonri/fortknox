"""Port of the `complete_bokio_supplier_invoice(p_company_id, p_consent_id, p_invoice_id, p_run_id, p_source, p_expected,
p_plan, p_dry_run)` RPC (db_objects: purchasing, python_service; SECURITY DEFINER, migration
20260922172815_bokio_supplier_completion). Its callers are the Bokio supplier-invoice completion run (under the
company's completion lease, api.parties.bokio_completion) and the provider migration's import follow-up.

It completes a migrated Bokio supplier invoice from the Bokio source: the VAT split of the header, the item rows, the
paid date from the settlement voucher and the primary document, and writes the migration_source_records provenance, a
SupplierInvoiceCompleted processing_history row and a receipt in bokio_supplier_completion_entries. A repeat under the
same run returns the saved receipt. Import mode (`plan = {"origin": "import"}`) only records provenance, and with no
invoice id takes a batch of `{invoice_id, source, voucher_id?}` and answers `{receipts}`.

The checks are the plpgsql's own expressions, evaluated by Postgres over the bound jsonb: casts, NaN, `round()` and
regex matches behave as they did. Each IF of the function is one statement here, in the function's order, so a cast
error and a refusal surface in the same order. jsonb values are passed and kept as jsonb text, so a JSON null stays a
jsonb null rather than becoming SQL NULL.

Caller rule (as record_bokio_upload, DECISIONS 2026-11-15): the trusted server path is a caller without a user
(`app.current_user_id() IS NULL`, Accounted's service role); a signed-in caller must be an owner/admin/member of the
company, else 42501 FORBIDDEN. The function-level `SET statement_timeout = '8s'` / `SET lock_timeout = '1s'` are set
transaction-locally inside a savepoint and the caller's values restored on the way out; a raise rolls the savepoint,
and with it the settings and every partial write, back.
"""

import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.supplier_invoices.rpc_common import RpcRaise
from api.supplier_invoices.voucher_settlement_rpc import attach_supplier_invoice_settlement_voucher

_ROW_KEYS = ("description", "quantity", "unit_price", "line_total", "vat_amount", "vat_rate", "account_number", "sort_order")
_ROW_NUMBERS = ("quantity", "unit_price", "line_total", "vat_amount", "vat_rate")


def _jsonb(value: Any) -> str | None:
  """A Python value as jsonb text (None is SQL NULL). Decimals keep their digits, as numeric in jsonb does."""
  if value is None:
    return None
  return _dump(value)


def _dump(value: Any) -> str:
  if value is None:
    return "null"
  if isinstance(value, bool):
    return "true" if value else "false"
  if isinstance(value, Decimal):
    return str(value)
  if isinstance(value, int | float):
    return json.dumps(value)
  if isinstance(value, dict):
    return "{" + ",".join(json.dumps(str(k)) + ":" + _dump(v) for k, v in value.items()) + "}"
  if isinstance(value, list | tuple):
    return "[" + ",".join(_dump(v) for v in value) + "]"
  if isinstance(value, date | datetime):
    return json.dumps(value.isoformat())
  return json.dumps(str(value))


async def _value(session: AsyncSession, sql: str, **params: Any) -> Any:
  return (await session.execute(text(sql), params)).scalar_one_or_none()


async def _row(session: AsyncSession, sql: str, **params: Any) -> Any:
  return (await session.execute(text(sql), params)).mappings().one_or_none()


async def complete_bokio_supplier_invoice(
  session: AsyncSession,
  company_id: UUID | None,
  consent_id: UUID,
  invoice_id: UUID | None,
  run_id: UUID | None,
  source: Any,
  expected: dict[str, Any] | None,
  plan: dict[str, Any] | None,
  dry_run: bool | None = True,
) -> dict[str, Any]:
  return await _complete_text(session, company_id, consent_id, invoice_id, run_id, _jsonb(source), _jsonb(expected), _jsonb(plan), dry_run)


async def _complete_text(
  session: AsyncSession,
  company_id: Any,
  consent_id: Any,
  invoice_id: Any,
  run_id: Any,
  source: str | None,
  expected: str | None,
  plan: str | None,
  dry_run: bool | None,
) -> dict[str, Any]:
  async with session.begin_nested():
    previous = (await session.execute(text("SELECT current_setting('statement_timeout') AS st, current_setting('lock_timeout') AS lt"))).one()
    await session.execute(text("SELECT set_config('statement_timeout', '8s', true), set_config('lock_timeout', '1s', true)"))
    result = await _complete(
      session,
      None if company_id is None else str(company_id),
      None if consent_id is None else str(consent_id),
      None if invoice_id is None else str(invoice_id),
      None if run_id is None else str(run_id),
      source,
      expected,
      plan,
      dry_run,
    )
    await session.execute(
      text("SELECT set_config('statement_timeout', :st, true), set_config('lock_timeout', :lt, true)"),
      {"st": previous.st, "lt": previous.lt},
    )
    return result


async def _complete(
  session: AsyncSession,
  company: str | None,
  consent: str | None,
  invoice_id: str | None,
  run: str | None,
  src: str | None,
  expected: str | None,
  plan: str | None,
  dry_run: bool | None,
) -> dict[str, Any]:
  # The DECLARE block: evaluated before anything else, so a malformed voucher_id fails first.
  declared = await _row(
    session,
    """
    SELECT (CAST(:plan AS jsonb)->>'voucher_id')::uuid AS voucher_id,
           (CAST(:plan AS jsonb)->'header')::text AS header,
           (CAST(:plan AS jsonb)->'items')::text AS rows,
           COALESCE(CAST(:plan AS jsonb)->>'origin' = 'import', false) AS import_mode,
           COALESCE(CAST(:plan AS jsonb)->>'reason', 'unresolved') AS outcome
    """,
    plan=plan,
  )
  voucher_id: UUID | None = declared["voucher_id"]
  header: str | None = declared["header"]
  rows: str | None = declared["rows"]
  import_mode: bool = declared["import_mode"]
  outcome: str = declared["outcome"]
  dry = True if dry_run is None else dry_run
  row_count = 0
  header_changed = False
  provenance_new = False
  attachment: str | None = None
  payment_date: Any = None
  event_uuid: str | None = None

  caller = await _row(
    session,
    """
    SELECT app.current_user_id() AS uid,
           app.current_user_id() IS NULL OR EXISTS (
             SELECT 1 FROM company_members
              WHERE company_id = CAST(:c AS uuid) AND user_id = app.current_user_id() AND role IN ('owner', 'admin', 'member')
           ) AS allowed
    """,
    c=company,
  )
  if not caller["allowed"]:
    raise RpcRaise("FORBIDDEN", "42501")
  uid: UUID | None = caller["uid"]

  c = await _row(
    session,
    """
    SELECT (SELECT cm.user_id FROM company_members cm WHERE cm.company_id = pc.company_id AND cm.role = 'owner'
             ORDER BY cm.user_id LIMIT 1) AS user_id,
           COALESCE(NULLIF(regexp_replace(pc.org_number, '[^[:alnum:]]', '', 'g'), ''), NULLIF(t.provider_company_id, ''), pc.id::text)
             AS account_key
      FROM provider_consents pc JOIN provider_consent_tokens t ON t.consent_id = pc.id
     WHERE pc.id = CAST(:consent AS uuid) AND pc.company_id = CAST(:c AS uuid) AND pc.provider = 'bokio' AND pc.status IN (0, 1)
     LIMIT 1
    """,
    consent=consent,
    c=company,
  )
  if c is None:
    raise RpcRaise("BOKIO_CONSENT_NOT_FOUND")
  account_key: str = c["account_key"]
  actor_user = uid if uid is not None else c["user_id"]

  if import_mode and await _value(session, "SELECT (CAST(:plan AS jsonb) - ARRAY['origin','voucher_id','voucher_kind']) <> '{}'::jsonb", plan=plan):
    raise RpcRaise("BOKIO_IMPORT_PLAN_INVALID")

  if import_mode and invoice_id is None:
    if await _value(
      session,
      "SELECT jsonb_typeof(CAST(:s AS jsonb)) IS DISTINCT FROM 'array' OR jsonb_array_length(CAST(:s AS jsonb)) > 100",
      s=src,
    ):
      raise RpcRaise("BOKIO_IMPORT_BATCH_INVALID")
    items = (
      await session.execute(text("SELECT value::text AS item FROM jsonb_array_elements(CAST(:s AS jsonb)) WITH ORDINALITY ORDER BY ordinality"), {"s": src})
    ).scalars()
    receipts: list[Any] = []
    for item in items.all():
      batch = await _row(
        session,
        """
        SELECT (CAST(:item AS jsonb)->>'invoice_id')::uuid AS invoice_id,
               (CAST(:item AS jsonb)->'source')::text AS source,
               (SELECT jsonb_build_object('updated_at', updated_at, 'total', total, 'supplier_id', supplier_id)::text
                  FROM supplier_invoices WHERE id = (CAST(:item AS jsonb)->>'invoice_id')::uuid AND company_id = CAST(:c AS uuid)) AS expected,
               (jsonb_build_object('origin', 'import') || CASE WHEN CAST(:item AS jsonb)->>'voucher_id' IS NOT NULL
                  THEN jsonb_build_object('voucher_id', CAST(:item AS jsonb)->>'voucher_id', 'voucher_kind', 'cash_purchase')
                  ELSE '{}'::jsonb END)::text AS plan
        """,
        item=item,
        c=company,
      )
      receipt = await _complete_text(session, company, consent, batch["invoice_id"], run, batch["source"], batch["expected"], batch["plan"], dry)
      receipts.append(receipt)
    return {"receipts": receipts}

  if not dry and not import_mode:
    w = await _row(
      session,
      """
      SELECT CAST(:run AS uuid) IS NULL OR w.run_id IS DISTINCT FROM CAST(:run AS uuid) OR w.lease_until IS NULL
               OR w.lease_until < clock_timestamp() OR w.consent_id IS DISTINCT FROM CAST(:consent AS uuid)
               OR w.account_key <> :k AS lost
        FROM bokio_supplier_completion_work w WHERE w.company_id = CAST(:c AS uuid) FOR UPDATE
      """,
      run=run,
      consent=consent,
      k=account_key,
      c=company,
    )
    if w is None or w["lost"]:
      raise RpcRaise("BOKIO_COMPLETION_LEASE_LOST")
    saved = await _row(
      session,
      """
      SELECT run_id = CAST(:run AS uuid) AS same_run, receipt FROM bokio_supplier_completion_entries
       WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid)
      """,
      run=run,
      c=company,
      i=invoice_id,
    )
    if saved is not None and saved["same_run"]:
      return saved["receipt"]  # type: ignore[no-any-return]

  # Same lock order as settlement attachment, including when called inside this transaction. No provider/network
  # operation holds these locks.
  if voucher_id is not None:
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('si-settlement-voucher:' || CAST(:v AS text), 0))"), {"v": str(voucher_id)})

  i = await _row(
    session,
    """
    SELECT id, status, currency, total, subtotal, subtotal_sek, vat_amount, vat_amount_sek, document_id, paid_at, invoice_date,
           created_at, is_credit_note, registration_journal_entry_id,
           jsonb_build_object('subtotal', subtotal, 'subtotal_sek', subtotal_sek, 'vat_amount', vat_amount, 'vat_amount_sek', vat_amount_sek,
                              'document_id', document_id, 'paid_at', paid_at)::text AS before_row,
           updated_at IS DISTINCT FROM (CAST(:e AS jsonb)->>'updated_at')::timestamptz
             OR total IS DISTINCT FROM (CAST(:e AS jsonb)->>'total')::numeric
             OR supplier_id IS DISTINCT FROM (CAST(:e AS jsonb)->>'supplier_id')::uuid AS concurrent
      FROM supplier_invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE
    """,
    i=invoice_id,
    c=company,
    e=expected,
  )
  if i is None:
    return {"outcome": "not_found", "changed": False}
  inv = dict(i)
  before_row: str = inv["before_row"]
  if inv["concurrent"]:
    return {"outcome": "concurrent_change", "changed": False}

  if src is not None:
    if await _value(
      session,
      """
      SELECT COALESCE(s->>'id', '') = '' OR i.total IS DISTINCT FROM (s->>'total')::numeric
             OR i.currency IS DISTINCT FROM s->>'currency'
             OR i.invoice_date IS DISTINCT FROM (s->>'invoice_date')::date
             -- A reused source number the import stored as payment_reference is the same invoice.
             OR (i.supplier_invoice_number IS DISTINCT FROM s->>'invoice_number'
                 AND NOT (i.supplier_invoice_number IS NULL AND i.payment_reference IS NOT DISTINCT FROM s->>'invoice_number'))
             OR i.supplier_id IS DISTINCT FROM (s->>'supplier_id')::uuid
             OR COALESCE(i.is_credit_note, false) IS DISTINCT FROM COALESCE((s->>'is_credit_note')::boolean, false)
        FROM supplier_invoices i, (SELECT CAST(:s AS jsonb) AS s) x
       WHERE i.id = CAST(:i AS uuid)
      """,
      s=src,
      i=invoice_id,
    ):
      raise RpcRaise("BOKIO_SOURCE_IDENTITY_MISMATCH")
    provenance = await _row(
      session,
      """
      SELECT target_id, source_metadata ? 'rule_version' AS versioned FROM migration_source_records
       WHERE company_id = CAST(:c AS uuid) AND provider = 'bokio' AND account_key = :k AND resource = 'supplierInvoices'
         AND source_id = CAST(:s AS jsonb)->>'id'
      """,
      c=company,
      k=account_key,
      s=src,
    )
    target = provenance["target_id"] if provenance is not None else None
    # NOT (previous_metadata ? 'rule_version') is NULL for a NULL source_metadata, and NULL OR false is not true.
    provenance_new = target is None or (provenance is not None and provenance["versioned"] is False)
    if import_mode and target is None and await _value(session, "SELECT CAST(:t AS timestamptz) < now() - interval '15 minutes'", t=inv["created_at"]):
      raise RpcRaise("BOKIO_IMPORT_NOT_FRESH")
    if target is not None and target != inv["id"]:
      raise RpcRaise("BOKIO_SOURCE_IDENTITY_MISMATCH")
    if await _value(
      session,
      """
      SELECT EXISTS (SELECT 1 FROM migration_source_records WHERE company_id = CAST(:c AS uuid) AND provider = 'bokio'
                       AND account_key = :k AND resource = 'supplierInvoices' AND target_id = CAST(:i AS uuid)
                       AND source_id <> CAST(:s AS jsonb)->>'id')
      """,
      c=company,
      k=account_key,
      i=invoice_id,
      s=src,
    ):
      raise RpcRaise("BOKIO_SOURCE_IDENTITY_MISMATCH")
  elif import_mode or header is not None or rows is not None or voucher_id is not None:
    raise RpcRaise("BOKIO_SOURCE_REQUIRED")

  ap = bank = booked_vat = None
  if voucher_id is not None:
    voucher = await _row(
      session,
      """
      SELECT je.id IS NULL OR je.status <> 'posted' OR je.reversed_by_id IS NOT NULL OR je.source_type IN ('opening_balance', 'storno')
             OR je.source_voucher_series IS DISTINCT FROM CAST(:s AS jsonb)#>>'{voucher,series}'
             OR je.source_voucher_number IS DISTINCT FROM (CAST(:s AS jsonb)#>>'{voucher,number}')::integer
             OR je.entry_date IS DISTINCT FROM (CAST(:s AS jsonb)#>>'{voucher,date}')::date AS mismatch
        FROM (SELECT 1) x LEFT JOIN journal_entries je ON je.id = CAST(:v AS uuid) AND je.company_id = CAST(:c AS uuid)
      """,
      s=src,
      v=str(voucher_id),
      c=company,
    )
    if voucher is None or voucher["mismatch"]:
      raise RpcRaise("BOKIO_VOUCHER_MISMATCH")
    sums = await _row(
      session,
      """
      SELECT COALESCE(sum(credit_amount - debit_amount) FILTER (WHERE account_number LIKE '244%'), 0) AS ap,
             COALESCE(sum(credit_amount - debit_amount) FILTER (WHERE account_number LIKE '19%'), 0) AS bank,
             COALESCE(sum(debit_amount - credit_amount) FILTER (WHERE account_number IN ('2640', '2641')), 0) AS booked_vat
        FROM journal_entry_lines WHERE journal_entry_id = CAST(:v AS uuid)
      """,
      v=str(voucher_id),
    )
    ap, bank, booked_vat = sums["ap"], sums["bank"], sums["booked_vat"]

  if inv["currency"] == "SEK" and not (inv["is_credit_note"] or False) and src is not None:
    if header is not None:
      values = await _row(
        session,
        "SELECT (CAST(:h AS jsonb)->>'subtotal')::numeric AS net, (CAST(:h AS jsonb)->>'vat_amount')::numeric AS vat",
        h=header,
      )
      net, vat = values["net"], values["vat"]
      if await _value(
        session,
        """
        SELECT CAST(:net AS numeric) IS NULL OR CAST(:vat AS numeric) IS NULL OR CAST(:net AS numeric) < 0 OR CAST(:vat AS numeric) < 0
               OR CAST(:net AS numeric) + CAST(:vat AS numeric) <> CAST(:total AS numeric)
               OR CAST(:net AS numeric)::text IN ('NaN', 'Infinity', '-Infinity') OR CAST(:vat AS numeric)::text IN ('NaN', 'Infinity', '-Infinity')
        """,
        net=net,
        vat=vat,
        total=inv["total"],
      ):
        raise RpcRaise("BOKIO_HEADER_INVALID")
      if await _value(
        session,
        """
        SELECT CAST(:s AS jsonb)->>'vat_source' = 'voucher' AND (CAST(:v AS uuid) IS NULL OR round(CAST(:booked_vat AS numeric), 2) <> CAST(:vat AS numeric)
          OR NOT ((round(CAST(:ap AS numeric), 2) = CAST(:total AS numeric) AND CAST(:bank AS numeric) = 0)
                  OR (CAST(:ap AS numeric) = 0 AND round(CAST(:bank AS numeric), 2) = CAST(:total AS numeric)
                      AND NOT EXISTS (SELECT 1 FROM journal_entry_lines WHERE journal_entry_id = CAST(:v AS uuid) AND account_number LIKE '244%')))
          OR EXISTS (SELECT 1 FROM journal_entry_lines WHERE journal_entry_id = CAST(:v AS uuid) AND account_number LIKE '26%'
                       AND account_number NOT IN ('2640', '2641')))
        """,
        s=src,
        v=None if voucher_id is None else str(voucher_id),
        booked_vat=booked_vat,
        vat=vat,
        ap=ap,
        bank=bank,
        total=inv["total"],
      ):
        raise RpcRaise("BOKIO_VAT_NOT_CORROBORATED")
      if await _value(session, "SELECT COALESCE(CAST(:s AS jsonb)->>'vat_source', '') NOT IN ('voucher', 'invoice_lines')", s=src):
        raise RpcRaise("BOKIO_VAT_NOT_CORROBORATED")
      # Missing header and existing rows are separate eligibility decisions.
      if await _value(
        session,
        """
        SELECT CAST(:subtotal AS numeric) = CAST(:total AS numeric) AND CAST(:vat_amount AS numeric) = 0 AND (
                 NOT EXISTS (SELECT 1 FROM supplier_invoice_items WHERE supplier_invoice_id = CAST(:i AS uuid))
                 OR EXISTS (SELECT 1 FROM supplier_invoice_items WHERE supplier_invoice_id = CAST(:i AS uuid)
                             HAVING sum(line_total) = CAST(:net AS numeric) AND sum(vat_amount) = CAST(:vat AS numeric)))
        """,
        subtotal=inv["subtotal"],
        total=inv["total"],
        vat_amount=inv["vat_amount"],
        i=invoice_id,
        net=net,
        vat=vat,
      ):
        header_changed = inv["subtotal"] != net or inv["vat_amount"] != vat
        inv["subtotal"] = inv["subtotal_sek"] = net
        inv["vat_amount"] = inv["vat_amount_sek"] = vat

    if rows is not None and not await _value(
      session, "SELECT EXISTS (SELECT 1 FROM supplier_invoice_items WHERE supplier_invoice_id = CAST(:i AS uuid))", i=invoice_id
    ):
      await _validate_rows(session, rows, inv)
      row_count = await _value(session, "SELECT jsonb_array_length(CAST(:r AS jsonb))", r=rows)
      if not dry:
        await session.execute(
          text("""
            INSERT INTO supplier_invoice_items (supplier_invoice_id, sort_order, description, quantity, unit, unit_price, line_total,
                                                account_number, vat_rate, vat_amount)
            SELECT CAST(:i AS uuid), r.sort_order, r.description, r.quantity, r.unit, r.unit_price, r.line_total, r.account_number, r.vat_rate, r.vat_amount
              FROM jsonb_to_recordset(CAST(:r AS jsonb)) r(sort_order integer, description text, quantity numeric, unit text, unit_price numeric,
                line_total numeric, account_number text, vat_rate numeric, vat_amount numeric)
          """),
          {"i": invoice_id, "r": rows},
        )

    if await _value(
      session,
      """
      SELECT CAST(:v AS uuid) IS NOT NULL AND CAST(:plan AS jsonb)->>'voucher_kind' = 'cash_purchase'
             AND round(CAST(:bank AS numeric), 2) = CAST(:total AS numeric) AND CAST(:ap AS numeric) = 0
             AND (CAST(:s AS jsonb)->>'remaining_amount')::numeric = 0 AND CAST(:reg AS uuid) IS NULL
      """,
      v=None if voucher_id is None else str(voucher_id),
      plan=plan,
      bank=bank,
      total=inv["total"],
      ap=ap,
      s=src,
      reg=None if inv["registration_journal_entry_id"] is None else str(inv["registration_journal_entry_id"]),
    ):
      if inv["status"] == "paid":
        attached = await attach_supplier_invoice_settlement_voucher(
          session, inv["id"], voucher_id, actor_user, company, "Bokio source invoice reference", dry, link_basis="import_carried_over"
        )
        attachment = _dump(attached)
        if attached.get("ok") is True:
          payment_date = attached.get("payment_date")
        elif attached.get("code") == "ATTACH_SI_SETTLEMENT_ALREADY_LINKED":
          payment_date = await _value(
            session,
            """
            SELECT p.payment_date FROM supplier_invoice_payments p
             WHERE p.company_id = CAST(:c AS uuid) AND p.supplier_invoice_id = CAST(:i AS uuid) AND p.journal_entry_id = CAST(:v AS uuid)
             LIMIT 1
            """,
            c=company,
            i=invoice_id,
            v=str(voucher_id),
          )
      else:
        attachment = '{"ok": false, "code": "PAYMENT_REFRESH_REQUIRED"}'

    dates = await _row(
      session,
      """
      SELECT CAST(:status AS text) = 'paid' AND CAST(:created_at AS timestamptz) < '2026-09-20T14:09:27Z'::timestamptz
               AND CAST(:paid_at AS timestamptz) = (CAST(:invoice_date AS date)::timestamp AT TIME ZONE 'UTC')
               AND NOT EXISTS (SELECT 1 FROM supplier_invoice_payments WHERE supplier_invoice_id = CAST(:i AS uuid)
                                 AND journal_entry_id IS DISTINCT FROM CAST(:v AS uuid)) AS fabricated,
             (CAST(CAST(:payment_date AS text) AS date)::timestamp + interval '12 hours') AT TIME ZONE 'UTC' AS paid_from_voucher,
             COALESCE((CAST(:plan AS jsonb)->>'clear_fabricated_date')::boolean, false) AS clear_fabricated
      """,
      status=inv["status"],
      created_at=inv["created_at"],
      paid_at=inv["paid_at"],
      invoice_date=inv["invoice_date"],
      i=invoice_id,
      v=None if voucher_id is None else str(voucher_id),
      payment_date=None if payment_date is None else str(payment_date),
      plan=plan,
    )
    fabricated = dates["fabricated"]
    if payment_date is not None and (inv["paid_at"] is None or fabricated):
      inv["paid_at"] = dates["paid_from_voucher"]
    elif fabricated and dates["clear_fabricated"] and attachment is None:
      inv["paid_at"] = None

  if inv["document_id"] is None and await _value(session, "SELECT jsonb_typeof(CAST(:s AS jsonb)->'upload_ids') = 'array'", s=src):
    resolution = await _row(
      session,
      """
      SELECT (SELECT count(DISTINCT value) FROM jsonb_array_elements_text(CAST(:s AS jsonb)->'upload_ids')) AS upload_count,
             count(DISTINCT m.source_id) AS resolved_count, count(DISTINCT m.target_id) AS document_count,
             (array_agg(m.target_id))[1] AS document_uuid
        FROM migration_source_records m JOIN document_attachments d ON d.id = m.target_id AND d.company_id = CAST(:c AS uuid)
       WHERE m.company_id = CAST(:c AS uuid) AND m.provider = 'bokio' AND m.account_key = :k AND m.resource = 'uploads'
         AND m.source_id IN (SELECT value FROM jsonb_array_elements_text(CAST(:s AS jsonb)->'upload_ids'))
      """,
      s=src,
      c=company,
      k=account_key,
    )
    if resolution["upload_count"] > 0 and resolution["resolved_count"] == resolution["upload_count"] and resolution["document_count"] == 1:
      inv["document_id"] = resolution["document_uuid"]

  state = await _row(
    session,
    """
    SELECT a.after_row::text AS after_row,
           CAST(:before AS jsonb) IS DISTINCT FROM a.after_row OR CAST(:row_count AS integer) > 0
             OR COALESCE((CAST(:attachment AS jsonb)->>'ok')::boolean, false) AS changed
      FROM (SELECT jsonb_build_object('subtotal', CAST(:subtotal AS numeric), 'subtotal_sek', CAST(:subtotal_sek AS numeric),
                                      'vat_amount', CAST(:vat_amount AS numeric), 'vat_amount_sek', CAST(:vat_amount_sek AS numeric),
                                      'document_id', CAST(:document_id AS uuid), 'paid_at', CAST(:paid_at AS timestamptz)) AS after_row) a
    """,
    before=before_row,
    row_count=row_count,
    attachment=attachment,
    subtotal=inv["subtotal"],
    subtotal_sek=inv["subtotal_sek"],
    vat_amount=inv["vat_amount"],
    vat_amount_sek=inv["vat_amount_sek"],
    document_id=None if inv["document_id"] is None else str(inv["document_id"]),
    paid_at=inv["paid_at"],
  )
  after_row: str = state["after_row"]
  changed: bool = state["changed"]
  if changed:
    outcome = "completed"

  if not dry and (changed or (import_mode and provenance_new)):
    await session.execute(
      text("""
        UPDATE supplier_invoices SET subtotal = :subtotal, subtotal_sek = :subtotal_sek, vat_amount = :vat_amount, vat_amount_sek = :vat_amount_sek,
               document_id = CAST(:document_id AS uuid), paid_at = CAST(:paid_at AS timestamptz)
         WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)
      """),
      {
        "subtotal": inv["subtotal"],
        "subtotal_sek": inv["subtotal_sek"],
        "vat_amount": inv["vat_amount"],
        "vat_amount_sek": inv["vat_amount_sek"],
        "document_id": None if inv["document_id"] is None else str(inv["document_id"]),
        "paid_at": inv["paid_at"],
        "i": invoice_id,
        "c": company,
      },
    )
    event_uuid = str(uuid4())
    await session.execute(
      text("""
        INSERT INTO processing_history (event_id, company_id, correlation_id, aggregate_type, aggregate_id, event_type, payload,
                                        payload_schema_version, actor, occurred_at)
        VALUES (CAST(:event AS uuid), CAST(:c AS uuid), CAST(:run AS uuid), 'SupplierInvoice', CAST(:i AS uuid), 'SupplierInvoiceCompleted',
                jsonb_build_object('source', CASE WHEN :import_mode THEN 'bokio-import' ELSE 'complete-bokio-supplier-invoices' END,
                  'provider', 'bokio', 'consent_id', CAST(:consent AS uuid), 'source_id', CAST(:s AS jsonb)->>'id', 'rule_version', 1,
                  'vat_source', CAST(:s AS jsonb)->>'vat_source', 'voucher_id', CAST(:v AS uuid), 'before', CAST(:before AS jsonb),
                  'after', CAST(:after AS jsonb), 'rows_inserted', CAST(:row_count AS integer), 'settlement', CAST(:attachment AS jsonb)),
                1,
                CASE WHEN CAST(:uid AS uuid) IS NOT NULL THEN jsonb_build_object('type', 'user', 'id', CAST(:uid AS uuid))
                     ELSE jsonb_build_object('type', 'cron', 'id', 'complete-bokio-supplier-invoices') END,
                clock_timestamp())
      """),
      {
        "event": event_uuid,
        "c": company,
        "run": run,
        "i": invoice_id,
        "import_mode": import_mode,
        "consent": consent,
        "s": src,
        "v": None if voucher_id is None else str(voucher_id),
        "before": before_row,
        "after": after_row,
        "row_count": row_count,
        "attachment": attachment,
        "uid": None if uid is None else str(uid),
      },
    )

  result: str = await _value(
    session,
    """
    SELECT jsonb_build_object('outcome', CAST(:outcome AS text), 'changed', CAST(:changed AS boolean), 'dry_run', CAST(:dry AS boolean),
                              'rows', CAST(:row_count AS integer), 'header_updated', CAST(:header_changed AS boolean),
                              'event_id', CAST(:event AS uuid), 'settlement', CAST(:attachment AS jsonb),
                              'before', CAST(:before AS jsonb), 'after', CAST(:after AS jsonb))::text
    """,
    outcome=outcome,
    changed=changed,
    dry=dry,
    row_count=row_count,
    header_changed=header_changed,
    event=event_uuid,
    attachment=attachment,
    before=before_row,
    after=after_row,
  )
  if not dry:
    if src is not None:
      await session.execute(
        text("""
          INSERT INTO migration_source_records (company_id, user_id, provider, account_key, resource, source_id, target_id, source_metadata)
          VALUES (CAST(:c AS uuid), CAST(:u AS uuid), 'bokio', :k, 'supplierInvoices', CAST(:s AS jsonb)->>'id', CAST(:i AS uuid),
                  jsonb_build_object('upload_ids', COALESCE(CAST(:s AS jsonb)->'upload_ids', '[]'::jsonb), 'vat_source', CAST(:s AS jsonb)->>'vat_source',
                                     'voucher', CAST(:s AS jsonb)->'voucher', 'rule_version', 1))
          ON CONFLICT (company_id, provider, account_key, resource, source_id) DO UPDATE SET source_metadata = EXCLUDED.source_metadata
        """),
        {"c": company, "u": None if actor_user is None else str(actor_user), "k": account_key, "s": src, "i": str(inv["id"])},
      )
    if not import_mode:
      await session.execute(
        text("""
          INSERT INTO bokio_supplier_completion_entries (company_id, invoice_id, source_id, outcome, run_id, receipt, next_attempt_at)
          VALUES (CAST(:c AS uuid), CAST(:i AS uuid), CAST(:s AS jsonb)->>'id', :outcome, CAST(:run AS uuid), CAST(:result AS jsonb),
                  now() + CASE WHEN :outcome IN ('provider_evidence_deferred', 'write_rejected') THEN interval '15 minutes' ELSE interval '1 day' END)
          ON CONFLICT (company_id, invoice_id) DO UPDATE SET source_id = EXCLUDED.source_id, outcome = EXCLUDED.outcome,
            run_id = EXCLUDED.run_id, receipt = EXCLUDED.receipt, next_attempt_at = EXCLUDED.next_attempt_at
        """),
        {"c": company, "i": str(inv["id"]), "s": src, "outcome": outcome, "run": run, "result": result},
      )
  return await _value(session, "SELECT CAST(:r AS jsonb)", r=result)  # type: ignore[no-any-return]


async def _validate_rows(session: AsyncSession, rows: str, inv: dict[str, Any]) -> None:
  if await _value(
    session, "SELECT jsonb_typeof(CAST(:r AS jsonb)) IS DISTINCT FROM 'array' OR jsonb_array_length(CAST(:r AS jsonb)) NOT BETWEEN 1 AND 1000", r=rows
  ):
    raise RpcRaise("BOKIO_ROWS_INVALID")
  sums = await _row(
    session,
    "SELECT sum((r->>'line_total')::numeric) AS net, sum((r->>'vat_amount')::numeric) AS vat FROM jsonb_array_elements(CAST(:r AS jsonb)) r",
    r=rows,
  )
  if await _value(
    session,
    "SELECT CAST(:net AS numeric) IS DISTINCT FROM CAST(:subtotal AS numeric) OR CAST(:vat AS numeric) IS DISTINCT FROM CAST(:vat_amount AS numeric)",
    net=sums["net"],
    vat=sums["vat"],
    subtotal=inv["subtotal"],
    vat_amount=inv["vat_amount"],
  ):
    raise RpcRaise("BOKIO_ROWS_MISMATCH")
  items = (
    await session.execute(text("SELECT value::text FROM jsonb_array_elements(CAST(:r AS jsonb)) WITH ORDINALITY ORDER BY ordinality"), {"r": rows})
  ).scalars()
  for item in items.all():
    if await _value(session, "SELECT jsonb_typeof(CAST(:item AS jsonb)) IS DISTINCT FROM 'object'", item=item):
      raise RpcRaise("BOKIO_ROWS_INVALID")
    for key in _ROW_KEYS:
      if await _value(session, "SELECT CAST(:item AS jsonb)->>CAST(:key AS text) IS NULL", item=item, key=key):
        raise RpcRaise("BOKIO_ROWS_INVALID")
    if await _value(
      session,
      """
      SELECT EXISTS (SELECT 1 FROM jsonb_object_keys(CAST(:item AS jsonb)) k WHERE k NOT IN
               ('description', 'quantity', 'unit', 'unit_price', 'line_total', 'vat_amount', 'vat_rate', 'account_number', 'sort_order'))
             OR CAST(:item AS jsonb)->>'account_number' !~ '^[0-9]{4}$'
             OR (CAST(:item AS jsonb)->>'quantity')::numeric <= 0 OR (CAST(:item AS jsonb)->>'sort_order')::integer < 0
      """,
      item=item,
    ):
      raise RpcRaise("BOKIO_ROWS_INVALID")
    for key in _ROW_NUMBERS:
      if await _value(
        session,
        """
        SELECT (CAST(:item AS jsonb)->>CAST(:key AS text))::numeric < 0
               OR (CAST(:item AS jsonb)->>CAST(:key AS text))::numeric::text IN ('NaN', 'Infinity', '-Infinity')
        """,
        item=item,
        key=key,
      ):
        raise RpcRaise("BOKIO_ROWS_INVALID")
    if await _value(
      session,
      """
      SELECT round((CAST(:item AS jsonb)->>'line_total')::numeric * (CAST(:item AS jsonb)->>'vat_rate')::numeric, 2)
             <> (CAST(:item AS jsonb)->>'vat_amount')::numeric
      """,
      item=item,
    ):
      raise RpcRaise("BOKIO_ROWS_INVALID")
