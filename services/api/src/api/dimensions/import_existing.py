"""Registering the dimension codes already on journal lines ("Importera befintliga koder"), port of
src/lib/dimensions/import-existing.ts, ported early by ledger.api.01.

Every {sie_dim_no: code} pair found in journal_entry_lines.dimensions without a registry row gets one, archived
(is_active false) and named by its code, so the registry is complete for the history without filling the pickers. A
dimension number no registry row has (tagged through raw v1 JSON or MCP before the register existed) gets its
dimension too, so no code is skipped. Idempotent: a second run creates nothing.

It is part of turning dimensions on (api.companies.settings_service runs it when dimensions_enabled goes from off to
on); POST /dimensions/import-existing runs it again on request.
"""

import re
from typing import Any

from sqlalchemy import text

from api.accounts.ops import LedgerOperationContext, OperationOutcome, failure
from api.common.error_messages import get_error_message
from api.dimensions.ensure import ensure_company_dimensions
from api.dimensions.value_events import dimension_value_snapshot, emit_dimension_values_created

_SANITIZE = re.compile(r'["{}]')


def _js_number_key(key: str) -> float:
  """Number(key) for an object key: '' is 0, surrounding whitespace is ignored, anything non-numeric is NaN."""
  stripped = key.strip()
  if stripped == "":
    return 0.0
  try:
    return float(stripped) if re.fullmatch(r"[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][+-]?[0-9]+)?", stripped) else float("nan")
  except ValueError:
    return float("nan")


def _utf16_slice(value: str, end: int) -> str:
  """String.prototype.slice(0, end) counts UTF-16 code units."""
  encoded = value.encode("utf-16-le")[: end * 2]
  return encoded.decode("utf-16-le", errors="ignore")


async def import_existing_dimension_codes(ctx: LedgerOperationContext) -> OperationOutcome:
  """`{created}`: the number of dimension_values rows this run created."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log

  try:
    async with session.begin_nested():
      await ensure_company_dimensions(session, company_id)
  except Exception as error:
    log.error("ensure_company_dimensions failed", error=str(error))  # noqa: TRY400 (the TS's log.error)
    return failure("UNKNOWN_ERROR", error=error)

  try:
    async with session.begin_nested():
      # 1. Every {dim_no: code} pair used on this company's lines. journal_entry_lines has no company_id: the scope
      #    comes from the parent entries (Accounted drove this through fetchEntryLines to keep PostgREST from a
      #    correlated LATERAL join; one join here).
      lines = (
        await session.execute(
          text("""
            SELECT l.id, l.dimensions FROM journal_entry_lines l
            JOIN journal_entries je ON je.id = l.journal_entry_id
            WHERE je.company_id = :c AND l.dimensions <> '{}'::jsonb
            ORDER BY l.id
          """),
          {"c": company_id},
        )
      ).all()

      codes_by_dim_no: dict[int, dict[str, None]] = {}
      for line in lines:
        if not line.dimensions or not isinstance(line.dimensions, dict):
          continue
        for key, code in line.dimensions.items():
          dim_no = _js_number_key(key)
          if not dim_no.is_integer() or dim_no < 1:
            continue
          if not isinstance(code, str) or len(code) == 0:
            continue
          # Sanitized exactly like the PR1 substrate backfill (left(regexp_replace(code, '["{}]', '', 'g'), 40)) so
          # candidates satisfy the dimension_values code CHECK; codes that sanitize to empty are dropped, and the
          # set de-duplicates post-sanitization.
          sanitized = _utf16_slice(_SANITIZE.sub("", code), 40)
          if len(sanitized) == 0:
            continue
          codes_by_dim_no.setdefault(int(dim_no), {})[sanitized] = None

      if not codes_by_dim_no:
        return OperationOutcome(ok=True, data={"created": 0})

      # 2. Registry state: dim_no -> dimension_id, plus the existing value codes.
      dims = (await session.execute(text("SELECT id, sie_dim_no, name FROM dimensions WHERE company_id = :c"), {"c": company_id})).all()
      dim_id_by_no: dict[int, Any] = {d.sie_dim_no: d.id for d in dims}
      # For the events of the values created below.
      dim_by_id: dict[Any, dict[str, Any]] = {d.id: {"sie_dim_no": d.sie_dim_no, "name": d.name} for d in dims}

      # 3. Registry rows for the numbers seen on lines but missing from the registry. A concurrent creator must not
      #    abort the batch: the survivor's row wins (ON CONFLICT DO NOTHING, and its row is not returned).
      missing_dim_nos = [n for n in codes_by_dim_no if n not in dim_id_by_no]
      if missing_dim_nos:
        created_dims = (
          await session.execute(
            text("""
              INSERT INTO dimensions (company_id, sie_dim_no, name, is_system)
              SELECT :c, n, 'Dimension ' || n, false FROM unnest(CAST(:nos AS integer[])) WITH ORDINALITY AS t(n, ord) ORDER BY ord
              ON CONFLICT (company_id, sie_dim_no) DO NOTHING
              RETURNING id, sie_dim_no, name
            """),
            {"c": company_id, "nos": missing_dim_nos},
          )
        ).all()
        for d in created_dims:
          dim_by_id[d.id] = {"sie_dim_no": d.sie_dim_no, "name": d.name}
          dim_id_by_no[d.sie_dim_no] = d.id

      existing_values = (await session.execute(text("SELECT dimension_id, code FROM dimension_values WHERE company_id = :c"), {"c": company_id})).all()
      existing = {(v.dimension_id, v.code) for v in existing_values}

      # 4. The missing values: name = code (the line map carries no display name), is_active = false so pickers stay
      #    clean until the user promotes the codes they still use.
      inserts: list[dict[str, Any]] = []
      for dim_no, codes in codes_by_dim_no.items():
        dimension_id = dim_id_by_no.get(dim_no)
        if not dimension_id:
          continue
        for code in codes:
          if (dimension_id, code) in existing:
            continue
          inserts.append({"c": company_id, "d": dimension_id, "code": code})

      # A duplicate (raced insert, or a code the snapshot missed) is skipped instead of aborting the batch;
      # `created` counts the rows actually inserted.
      inserted_rows: list[dict[str, Any]] = []
      for row in inserts:
        result = await session.execute(
          text("""
            INSERT INTO dimension_values (company_id, dimension_id, code, name, is_active)
            VALUES (:c, :d, :code, :code, false)
            ON CONFLICT (company_id, dimension_id, code) DO NOTHING
            RETURNING id, dimension_id, code, name, is_active, start_date, end_date
          """),
          row,
        )
        inserted_rows.extend(dict(r) for r in result.mappings().all())
      created = len(inserted_rows)

    # Announce each registered code (dimension_value.created, archived).
    await emit_dimension_values_created(
      session,
      company_id=company_id,
      user_id=str(ctx.user_id),
      values=[dimension_value_snapshot(r, dim_by_id[r["dimension_id"]]) for r in inserted_rows if r["dimension_id"] in dim_by_id],
    )
    return OperationOutcome(ok=True, data={"created": created})
  except Exception as err:
    log.error("dimension import-existing failed", error=str(err))  # noqa: TRY400 (the TS's log.error)
    return failure("DIMENSION_IMPORT_FAILED", details={"reason": get_error_message(err)})
