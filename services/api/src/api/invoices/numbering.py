"""Invoice numbering: the `invoice_number_series_status`, `peek_next_invoice_number`, `generate_invoice_number`,
`generate_delivery_note_number` and `generate_quote_number` RPCs (db_objects: invoicing, python_service), ported
statement by statement from their plpgsql bodies, and src/lib/invoices/ensure-invoice-number.ts.

The invoices already in the books decide where the series stands: a number is issued only when no higher one exists.

The RPCs' fail-closed gate trusted a caller without auth.uid() (service role or a direct connection) and otherwise
required a company_members row (42501). Here the caller is the session's acting user (api.common.db context); a
session without one is the trusted service path, as in the other ported numbering RPCs (generate_article_number).
Each RPC runs in a savepoint, as it ran as one statement: a RAISE becomes RpcError (message and SQLSTATE).
"""

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.db import current_db_context
from api.common.errors import error_response_from_code
from api.common.user_facing import user_facing
from api.parties.rpc import RpcError


async def _guard_member(session: AsyncSession, company_id: UUID | str) -> None:
  ctx = current_db_context(session)
  if ctx is None or ctx.user_id is None:
    return
  member = (
    await session.execute(text("SELECT 1 FROM company_members WHERE user_id = :u AND company_id = CAST(:c AS uuid)"), {"u": ctx.user_id, "c": str(company_id)})
  ).scalar_one_or_none()
  if member is None:
    raise RpcError(f"unauthorized: caller is not a member of company {company_id}", "42501")


async def _guard_writer(session: AsyncSession, company_id: UUID | str) -> None:
  """generate_quote_number's gate (20260902222000): a member AND not a viewer, so a viewer cannot consume the series."""
  ctx = current_db_context(session)
  if ctx is None or ctx.user_id is None:
    return
  member = (
    await session.execute(
      text("SELECT 1 FROM company_members WHERE user_id = :u AND company_id = CAST(:c AS uuid) AND role <> 'viewer'"),
      {"u": ctx.user_id, "c": str(company_id)},
    )
  ).scalar_one_or_none()
  if member is None:
    raise RpcError(f"unauthorized: caller may not allocate quote numbers for company {company_id}", "42501")


# The same gate guards the other numbering RPCs of the module (generate_sales_order_number).
guard_member = _guard_member


class SeriesBehind(RpcError):
  """generate_invoice_number's refusal (PT409 INVOICE_NUMBER_SERIES_BEHIND) with its DETAIL."""

  def __init__(self, series: dict[str, Any]) -> None:
    super().__init__("INVOICE_NUMBER_SERIES_BEHIND", "PT409")
    self.series = series


# The invoice_number_series_position helper: next_value is the first value from the counter on that no invoice uses,
# highest_value the highest value in the series. Accounted's own year-style numbers from before 2026-05-11 (closed) do
# not count towards the highest.
_SERIES_POSITION_SQL = text(r"""
  WITH series AS (
    SELECT
      substr(i.invoice_number, length(CAST(:prefix AS text)) + 1)::numeric AS v,
      (i.created_at < timestamptz '2026-05-11 00:00:00+00'
        AND substr(i.invoice_number, length(CAST(:prefix AS text)) + 1) ~ '^20[0-9]{2}[0-9]{3,}$') AS closed
    FROM invoices i
    WHERE i.company_id = CAST(:c AS uuid)
      AND i.invoice_number IS NOT NULL
      AND CASE WHEN CAST(:proforma AS boolean) THEN i.document_type = 'proforma' ELSE COALESCE(i.document_type, 'invoice') = 'invoice' END
      AND starts_with(i.invoice_number, CAST(:prefix AS text))
      AND substr(i.invoice_number, length(CAST(:prefix AS text)) + 1) ~ '^[0-9]{1,15}$'
  ),
  used AS (SELECT DISTINCT v FROM series WHERE v >= CAST(:counter AS bigint)),
  -- A run of consecutive used values starting at the counter has v - row_number() = counter - 1 on every row.
  run AS (SELECT v, v - row_number() OVER (ORDER BY v) AS grp FROM used)
  SELECT
    CASE
      WHEN NOT EXISTS (SELECT 1 FROM used WHERE v = CAST(:counter AS bigint)) THEN CAST(:counter AS bigint)
      ELSE (SELECT max(v) + 1 FROM run WHERE grp = CAST(:counter AS bigint) - 1)::bigint
    END AS next_value,
    (SELECT max(v) FROM series WHERE NOT closed)::bigint AS highest_value
""")


async def _series_position(session: AsyncSession, company_id: UUID | str, prefix: str, counter: int, proforma: bool) -> tuple[int, int | None]:
  row = (await session.execute(_SERIES_POSITION_SQL, {"c": str(company_id), "prefix": prefix, "counter": counter, "proforma": proforma})).one()
  return row.next_value, row.highest_value


def _series_columns(proforma: bool) -> str:
  if proforma:
    return "'PF-' AS prefix, next_proforma_number AS counter"
  return "COALESCE(invoice_prefix, '') AS prefix, next_invoice_number AS counter"


def _format(prefix: str, number: int) -> str:
  return prefix + str(number).rjust(3, "0")


async def invoice_number_series_status(
  session: AsyncSession, company_id: UUID | str, document_type: str | None = "invoice", prefix: str | None = None, next_number: int | None = None
) -> dict[str, Any] | None:
  """The `invoice_number_series_status` RPC: where the company's invoice series stands, or how a proposed prefix and next
  number would stand ({prefix, next_invoice_number, next_number, highest_number, behind, first_allowed}); None without a
  settings row. A caller with a user in its context must be a member of the company (42501)."""
  proforma = document_type == "proforma"
  try:
    async with session.begin_nested():
      await _guard_member(session, company_id)
      row = (
        await session.execute(text(f"SELECT {_series_columns(proforma)} FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": str(company_id)})
      ).first()
      if row is None or row.counter is None:
        return None
      # A proposed prefix or next number (the settings check) is judged in place of the stored one.
      series = prefix if prefix is not None and not proforma else row.prefix
      counter = next_number if next_number is not None else row.counter
      next_value, highest = await _series_position(session, company_id, series, counter, proforma)
  except DBAPIError as e:
    raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e
  behind = highest is not None and highest > next_value
  return {
    "prefix": series,
    "next_invoice_number": counter,
    "next_number": None if behind else _format(series, next_value),
    "highest_number": highest,
    "behind": behind,
    "first_allowed": highest + 1 if highest is not None else 1,
  }


async def peek_next_invoice_number(session: AsyncSession, company_id: UUID | str, document_type: str | None = "invoice") -> str | None:
  """Previews the next invoice number without consuming it ('F001' for a fresh company with prefix F); None when the
  company has no settings row or its series is behind."""
  status = await invoice_number_series_status(session, company_id, document_type)
  return status["next_number"] if status is not None else None


async def generate_invoice_number(session: AsyncSession, company_id: UUID | str, invoice_id: UUID | str, document_type: str | None = "invoice") -> str:
  """Allocates and persists the next invoice number for the invoice: the first value from the counter on that no invoice
  of the series uses. Idempotent: a numbered invoice keeps its number without consuming one; the invoice row is locked
  FOR UPDATE, so two callers racing on the same draft get the same number. A series that already has a higher number is
  refused (SeriesBehind, PT409) with nothing written."""
  proforma = document_type == "proforma"
  try:
    async with session.begin_nested():
      await _guard_member(session, company_id)
      found = (
        await session.execute(
          text("SELECT invoice_number FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE"),
          {"i": str(invoice_id), "c": str(company_id)},
        )
      ).first()
      if found is None:
        raise RpcError(f"Invoice {invoice_id} not found in company {company_id}")
      if found.invoice_number is not None:
        return found.invoice_number

      # The settings row is the company's numbering lock: one issuer at a time.
      row = (
        await session.execute(
          text(f"SELECT {_series_columns(proforma)} FROM company_settings WHERE company_id = CAST(:c AS uuid) FOR UPDATE"), {"c": str(company_id)}
        )
      ).first()
      if row is None or row.counter is None:
        raise RpcError(f"Company settings not found for company {company_id}")

      next_value, highest = await _series_position(session, company_id, row.prefix, row.counter, proforma)
      # A higher number already exists: the next one would land inside or under the series.
      if highest is not None and highest > next_value:
        raise SeriesBehind({"prefix": row.prefix, "next_invoice_number": row.counter, "highest_number": highest, "first_allowed": highest + 1})
      if next_value >= 2147483647:
        raise RpcError(f"Invoice number series of company {company_id} is exhausted")

      final = _format(row.prefix, next_value)
      column = "next_proforma_number" if proforma else "next_invoice_number"
      await session.execute(
        text(f"UPDATE company_settings SET {column} = :n, updated_at = now() WHERE company_id = CAST(:c AS uuid)"), {"n": next_value + 1, "c": str(company_id)}
      )
      await session.execute(
        text("UPDATE invoices SET invoice_number = :n WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)"),
        {"n": final, "i": str(invoice_id), "c": str(company_id)},
      )
      return final
  except DBAPIError as e:
    raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e


async def generate_delivery_note_number(session: AsyncSession, company_id: UUID | str) -> str:
  """The `generate_delivery_note_number(p_company_id)` RPC: allocates the next delivery-note number,
  `FS-<year>NNN` (the Swedish calendar year; at least three digits, never cut)."""
  try:
    async with session.begin_nested():
      await _guard_member(session, company_id)
      row = (
        await session.execute(
          text("""
            UPDATE company_settings SET next_delivery_note_number = next_delivery_note_number + 1, updated_at = now()
            WHERE company_id = CAST(:c AS uuid)
            RETURNING next_delivery_note_number - 1 AS number, EXTRACT(YEAR FROM public.stockholm_today())::int AS year
          """),
          {"c": str(company_id)},
        )
      ).first()
      if row is None or row.number is None:
        raise RpcError(f"Company settings not found for company {company_id}")
      return _format(f"FS-{row.year}", row.number)
  except DBAPIError as e:
    raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e


class InvoiceNumberSeriesBehindError(Exception):
  """The company's series already has a higher number than the next one, so issuing would fill a hole in the series or
  restart it (ML 17 kap 24 § p. 2). Nothing was used up. The company sets where its series continues
  (next_invoice_number, or a new invoice_prefix) and issues again."""

  code: Literal["INVOICE_NUMBER_SERIES_BEHIND"] = "INVOICE_NUMBER_SERIES_BEHIND"

  def __init__(self, details: dict[str, Any]) -> None:
    # Imported here: api.companies.invoice_number_series reads this module's RPC.
    from api.companies.invoice_number_series import InvoiceSeriesBehind, invoice_series_behind_messages

    series: InvoiceSeriesBehind = {
      "prefix": details["prefix"],
      "highest_number": details["highest_number"],
      "first_allowed": details["first_allowed"],
    }
    messages = invoice_series_behind_messages(series)
    super().__init__(messages["sv"])
    self.message = messages["sv"]
    self.message_en = messages["en"]
    self.details = series
    user_facing(self, self.code)


@dataclass(frozen=True, slots=True)
class NumberingFailure:
  code: str
  message_sv: str | None = None
  message_en: str | None = None
  details: dict[str, Any] | None = None

  def response(self, log: Any, request_id: str | None) -> JSONResponse:
    if self.details is None:
      return error_response_from_code(self.code, log, request_id=request_id)
    return error_response_from_code(self.code, log, request_id=request_id, message_sv=self.message_sv, message_en=self.message_en, details=self.details)


def invoice_numbering_failure(err: BaseException, fallback_code: str) -> NumberingFailure:
  """How a door answers a failed numbering: the series refusal with its own code, sentence and numbers (the company can
  act on it), anything else with the door's own code."""
  if isinstance(err, InvoiceNumberSeriesBehindError):
    return NumberingFailure(code=err.code, message_sv=err.message, message_en=err.message_en, details=dict(err.details))
  return NumberingFailure(code=fallback_code)


async def ensure_invoice_number(session: AsyncSession, company_id: UUID | str, invoice: dict[str, Any]) -> str:
  """Assign an invoice number to a draft invoice (ensure-invoice-number.ts). Idempotent: if the row already has a
  number, returns it unchanged without consuming a sequence number. A proforma takes the next number of its own PF-
  series, a följesedel the next one of its FS- series; an invoice the next one of the company's invoice_prefix series.
  Raises InvoiceNumberSeriesBehindError when the series already has a higher number than the next one. A quote is never
  numbered here: it takes its OF- number at insert. Sets `invoice["invoice_number"]` as the TS mutated its argument."""
  if invoice.get("invoice_number"):
    return invoice["invoice_number"]

  # An F number on a följesedel or an offert would be a hole in the invoice series for good (ML 17 kap 24 § p. 2).
  if invoice.get("document_type") == "delivery_note":
    return await _ensure_delivery_note_number(session, company_id, invoice)
  if invoice.get("document_type") == "quote":
    raise RuntimeError("Failed to assign invoice number: a quote takes its OF- number at insert, never one from the invoice series")

  # Self-billing invoices we received carry the COUNTERPARTY's number; we must never consume our own löpnummerserie
  # for them (BFL 5 kap 6§).
  if invoice.get("is_self_billed"):
    if not invoice.get("external_invoice_number"):
      raise RuntimeError("Self-billed invoice is missing external_invoice_number")
    return invoice["external_invoice_number"]

  try:
    assigned = await generate_invoice_number(session, company_id, invoice["id"], invoice.get("document_type") or "invoice")
  except SeriesBehind as e:
    raise InvoiceNumberSeriesBehindError(e.series) from e
  except RpcError as e:
    raise RuntimeError(f"Failed to assign invoice number: {e.message}") from e
  if not assigned:
    raise RuntimeError("Failed to assign invoice number: no value returned")

  invoice["invoice_number"] = assigned
  return assigned


async def _ensure_delivery_note_number(session: AsyncSession, company_id: UUID | str, invoice: dict[str, Any]) -> str:
  """A följesedel's number from its FS- series (the number the create doors give one at insert), written only while the
  row still has none. A caller that lost that race reads the number the winner wrote; the FS number it drew stays
  unused, a gap in the följesedel series only, never in the invoice series."""
  try:
    drawn = await generate_delivery_note_number(session, company_id)
  except RpcError as e:
    raise RuntimeError(f"Failed to assign delivery note number: {e.message}") from e
  if not drawn:
    raise RuntimeError("Failed to assign delivery note number: no value returned")

  params = {"i": str(invoice["id"]), "c": str(company_id)}
  try:
    async with session.begin_nested():
      assigned = (
        await session.execute(
          text("""
            UPDATE invoices SET invoice_number = :n WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) AND invoice_number IS NULL
            RETURNING invoice_number
          """),
          {**params, "n": drawn},
        )
      ).scalar_one_or_none()
      if not assigned:
        assigned = (
          await session.execute(text("SELECT invoice_number FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)"), params)
        ).scalar_one_or_none()
  except DBAPIError as e:
    raise RuntimeError(f"Failed to assign delivery note number: {pg_error_message(e)}") from e
  if not assigned:
    raise RuntimeError("Failed to assign delivery note number: the delivery note was not found")

  invoice["invoice_number"] = assigned
  return assigned


async def generate_quote_number(session: AsyncSession, company_id: UUID | str) -> str:
  """The `generate_quote_number(p_company_id)` RPC: allocates the next offert number, `OF-nnn` (LPAD to at least 3,
  never truncated), from company_settings.next_quote_number."""
  try:
    async with session.begin_nested():
      await _guard_writer(session, company_id)
      number = (
        await session.execute(
          text("""
            UPDATE company_settings SET next_quote_number = next_quote_number + 1, updated_at = now()
            WHERE company_id = CAST(:c AS uuid) RETURNING next_quote_number - 1
          """),
          {"c": str(company_id)},
        )
      ).scalar_one_or_none()
      if number is None:
        raise RpcError(f"Company settings not found for company {company_id}")
      digits = str(number)
      return "OF-" + digits.rjust(max(3, len(digits)), "0")
  except DBAPIError as e:
    raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e
