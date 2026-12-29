"""Booking one point-of-sale business day as its daily takings voucher (port of src/lib/pos-sales/book-day.ts).

Draft -> claim -> commit through the posting port, as a webshop order is booked (book_order.book_order_through_engine). The claim
carries the archived answer's hash, so a fetch that replaced the day between the read and the claim makes the booking lose instead
of posting what the person did not see; the loser's draft is cancelled before it gets a voucher number. A DB index allows one live
voucher per day on top of that.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping import document_service, engine, posting_port
from api.bookkeeping.entry_preview import to_entry_preview
from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.rows import pg_value
from api.bookkeeping.service import BookkeepingDatabaseError, is_bookkeeping_error
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import today_iso_stockholm
from api.currency.currency_utils import resolve_sek_amount_or_null
from api.logging import Logger
from api.public_v1 import service as public_v1
from api.webshop_orders import pos_day_report
from api.webshop_orders.pos_evaluate import build_pos_day_entry, evaluate_pos_day, pos_day_description
from api.webshop_orders.pos_settings import resolve_pos_sales_settings
from api.webshop_orders.pos_types import normalize_day_summary

_log: Logger = structlog.get_logger("pos-sales.book-day")

DAY_COLUMNS = """id, company_id, connection_id, business_date, currency, status, review_reasons, gross, net, vat, tips, receipt_count, tenders,
  vat_groups, raw_sha256, fetched_at, fetch_count, changed_after_booking, latest_raw_sha256, latest_fetched_at, journal_entry_id,
  booked_at, booked_by, created_at, updated_at, day"""
"""A detail read: the summary plus the model. Never the provider's raw answer (it can be megabytes); that stays in the table for
the archive export."""


def pos_row(mapping: Mapping[str, Any]) -> dict[str, Any]:
  """A pos_connections or pos_sales_days row as PostgREST's JSON, except that numeric columns stay Decimal: they are booked."""
  return {key: value if isinstance(value, Decimal) else pg_value(value) for key, value in dict(mapping).items()}


def _refused(code: str, *, error: BaseException | None = None, **details: Any) -> dict[str, Any]:
  return {"ok": False, "code": code, **({"details": details} if details else {}), **({"error": error} if error is not None else {})}


async def load_day_and_connection(session: AsyncSession, company_id: Any, day_id: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
  """loadDayAndConnection: the day and its connection, or None (an id that is not a uuid included)."""
  scope = {"c": str(company_id)}
  day = (
    await attempt(
      session,
      f"SELECT {DAY_COLUMNS} FROM pos_sales_days WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)",
      scope | {"id": str(day_id)},
    )
  ).first
  if day is None:
    return None
  connection = (
    await attempt(
      session,
      """SELECT id, company_id, provider, provider_name, venue_ref, venue_name, settings, status FROM pos_connections
          WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)""",
      scope | {"id": str(day["connection_id"])},
    )
  ).first
  return None if connection is None else (normalize_day_summary(pos_row(day)), pos_row(connection))


async def _archive_day_report(
  session: AsyncSession,
  company_id: str,
  user_id: Any,
  *,
  day: Mapping[str, Any],
  connection: Mapping[str, Any],
  entry: Mapping[str, Any],
  input_: Mapping[str, Any],
  log: Logger,
) -> str | None:
  """Archive the day report on the committed verifikat. Never raises: a missing underlag surfaces on the worklist."""
  entry_id = str(entry["id"])
  try:
    settings = await attempt(session, "SELECT company_name, org_number FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": company_id})
    company = settings.first or {}
    pdf = await pos_day_report.render_pos_day_report(
      pos_day_report.PosDayReportInput(
        day=day["day"],
        venue_name=connection["venue_name"],
        provider_name=connection["provider_name"],
        company_name=company.get("company_name"),
        org_number=company.get("org_number"),
        fetched_at=day["fetched_at"],
        raw_sha256=day["raw_sha256"],
        lines=input_["lines"],
        voucher_label=format_voucher(entry) if entry.get("voucher_series") and entry.get("voucher_number") else None,
        generated_at=today_iso_stockholm(),
      )
    )
    async with session.begin_nested():
      document = await document_service.upload_document(
        session,
        user_id,
        company_id,
        {"name": pos_day_report.pos_day_report_filename(day["day"]["businessDate"], connection["venue_name"]), "buffer": pdf, "type": "application/pdf"},
        {
          "upload_source": "system",
          "journal_entry_id": entry_id,
          # The day's own report on the day's own verifikat.
          "linkBasis": link_basis_columns("system_derived"),
          "extractionOwner": "none",
        },
      )
    return str(document["id"])
  except Exception as err:
    log.error("failed to archive the pos day report", error=repr(err), dayId=day["id"], journalEntryId=entry_id)  # noqa: TRY400
    return None


def pos_day_business_event(day: Mapping[str, Any], link_basis: LinkBasisColumns) -> dict[str, Any]:
  """posDayBusinessEvent: the business event of a booked kassa day (kind sale.pos_daily_takings), recorded while POSTING_EVENTS is
  shadow or strict, never built while it is off. Pure. The day's own row is named by the verifikat's source_id; the day report is
  archived after the commit, so it is not in the evidence."""
  currency = (day["currency"] or day["day"]["currency"]).upper()
  vat_sek = resolve_sek_amount_or_null(abs(day["vat"]), None, currency, None)
  evidence = link_basis["link_evidence"]
  return {
    "kind": "sale.pos_daily_takings",
    "category": "income.sales",
    "occurredOn": day["business_date"],
    "currency": currency,
    "amount": abs(day["gross"]),
    "amountSek": resolve_sek_amount_or_null(abs(day["gross"]), None, currency, None),
    "taxAmounts": [{"tax": "vat", "treatment": None, "amount_sek": vat_sek}] if vat_sek is not None and vat_sek > 0 else [],
    "evidence": {
      "direction": "out" if day["gross"] < 0 else "in",
      "link_basis": link_basis["link_basis"],
      **({"link_evidence": evidence} if evidence is not None else {}),
    },
    "pendingOperationId": (evidence or {}).get("pending_operation_id"),
    "mappingVersion": mapping_version("posDailyTakings"),
    "jurisdiction": "SE",
  }


def _entry_notes(model: Mapping[str, Any]) -> str:
  report = "Underlag: dagsrapport kassa."
  if not model["firstReceiptNumber"]:
    return report
  return f"Kvitto {model['firstReceiptNumber']}-{model['lastReceiptNumber']}, {model['receiptCount']} st. {report}"


async def book_pos_sales_day(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any], *, dry_run: bool = False, log: Logger = _log
) -> dict[str, Any]:
  """bookPosSalesDay. `input_`: day_id, and optionally acknowledge_issues (book although the provider reported issues; the person
  read the report; never overrides a missing account) and expected_raw_sha256 (the hash of the day the person reviewed; the booking
  is refused if the day changed since).

  `{ok: True, created: True, data[, warnings]}`, `{ok: True, dryRun: True, preview}` or `{ok: False, code[, details][, error]}`."""
  company = str(company_id)
  loaded = await load_day_and_connection(session, company, input_["day_id"])
  if loaded is None:
    return _refused("POS_DAY_NOT_FOUND", day_id=input_["day_id"])
  day, connection = loaded
  day_id, business_date, model = day["id"], day["business_date"], day["day"]

  if day["journal_entry_id"]:
    return _refused("POS_DAY_ALREADY_BOOKED", journal_entry_id=day["journal_entry_id"])
  expected = input_.get("expected_raw_sha256")
  if expected and expected != day["raw_sha256"]:
    return _refused("POS_DAY_CHANGED", raw_sha256=day["raw_sha256"])

  settings = resolve_pos_sales_settings(connection["settings"])
  evaluation = evaluate_pos_day(model, settings)
  if evaluation.status == "empty":
    return _refused("POS_DAY_EMPTY", business_date=business_date)
  if evaluation.status == "needs_review" and not (evaluation.acknowledgeable and input_.get("acknowledge_issues")):
    return _refused("POS_DAY_NEEDS_REVIEW", reasons=evaluation.reasons, acknowledgeable=evaluation.acknowledgeable)
  entry = build_pos_day_entry(model, settings)
  if entry.problems:
    return _refused("POS_DAY_NEEDS_REVIEW", reasons=entry.problems, acknowledgeable=False)

  verdict = await public_v1.check_period_lock(session, company, business_date)
  if verdict["locked"]:
    return _refused("PERIOD_LOCKED", reason=verdict["reason"], entry_date=business_date)
  fiscal_period_id = await engine.find_fiscal_period(session, company, business_date)
  if not fiscal_period_id:
    return _refused("POS_DAY_NO_FISCAL_PERIOD", entry_date=business_date)

  entry_input: dict[str, Any] = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": business_date,
    "description": pos_day_description(model, connection["venue_name"], connection["provider_name"]),
    "source_type": "pos_daily_sales",
    "source_id": day_id,
    "notes": _entry_notes(model),
    "lines": entry.lines,
  }

  if dry_run:
    return {
      "ok": True,
      "dryRun": True,
      "preview": {
        "day_id": day_id,
        "business_date": business_date,
        "venue_name": connection["venue_name"],
        "provider_name": connection["provider_name"],
        "raw_sha256": day["raw_sha256"],
        "acknowledged_issues": evaluation.reasons,
        "journal_entry": to_entry_preview(entry_input),
      },
    }

  try:
    # The business event is recorded first and linked to the draft, before the claim below and before a voucher number is drawn.
    draft = await posting_port.draft_journal_entry(
      session, company, user_id, event=lambda: pos_day_business_event(day, link_basis_columns("user_created")), input_=entry_input
    )
  except Exception as err:
    # The live-voucher index: another booking of this day holds a draft or a posted voucher.
    if isinstance(err, BookkeepingDatabaseError) and err.pgCode == "23505":
      return _refused("POS_DAY_ALREADY_BOOKED", day_id=day_id)
    if is_bookkeeping_error(err):
      return _refused("POS_DAY_BOOKING_FAILED", error=err)
    log.error("pos day draft failed", error=repr(err), dayId=day_id)  # noqa: TRY400
    return _refused("POS_DAY_BOOKING_FAILED")
  draft_id = str(draft["id"])

  scope = {"id": day_id, "c": company, "draft": draft_id}
  claimed = await attempt(
    session,
    """UPDATE pos_sales_days SET journal_entry_id = CAST(:draft AS uuid)
        WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND journal_entry_id IS NULL AND raw_sha256 = :sha RETURNING id""",
    scope | {"sha": day["raw_sha256"]},
  )
  if not claimed.rows:
    await engine.cancel_failed_draft(session, draft_id)
    if claimed.error is not None:
      log.error("pos day claim failed", error=db_message(claimed.error), dayId=day_id)
      return _refused("POS_DAY_BOOKING_FAILED")
    # Booked by someone else, or replaced by a newer fetch, since our read.
    now = (
      await attempt(
        session,
        "SELECT journal_entry_id, raw_sha256 FROM pos_sales_days WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": day_id, "c": company},
      )
    ).first or {}
    if now.get("journal_entry_id"):
      return _refused("POS_DAY_ALREADY_BOOKED", journal_entry_id=str(now["journal_entry_id"]))
    return _refused("POS_DAY_CHANGED", raw_sha256=now.get("raw_sha256"))

  try:
    committed: Mapping[str, Any] = await posting_port.commit_journal_entry(session, company, user_id, entry_id=draft_id)
  except Exception as err:
    # A commit whose answer was lost may still have posted: a posted voucher keeps its link (the freeze trigger refuses the unlink
    # anyway) and the day is marked booked below.
    landed = (
      await attempt(
        session,
        """SELECT id, status, voucher_series, voucher_number FROM journal_entries
            WHERE id = CAST(:draft AS uuid) AND company_id = CAST(:c AS uuid)""",
        {"draft": draft_id, "c": company},
      )
    ).first
    if landed is None or landed["status"] != "posted":
      await attempt(
        session,
        """UPDATE pos_sales_days SET journal_entry_id = NULL
            WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:draft AS uuid)""",
        scope,
      )
      await engine.cancel_failed_draft(session, draft_id)
      if is_bookkeeping_error(err):
        return _refused("POS_DAY_BOOKING_FAILED", error=err)
      log.error("pos day commit failed", error=repr(err), dayId=day_id, entryId=draft_id)  # noqa: TRY400
      return _refused("POS_DAY_BOOKING_FAILED")
    log.warning("pos day commit answered an error but the voucher is posted", dayId=day_id, entryId=draft_id)
    committed = landed

  marked = await attempt(
    session,
    """UPDATE pos_sales_days SET status = 'booked', booked_at = :at, booked_by = CAST(:u AS uuid), review_reasons = '[]'::jsonb
        WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:draft AS uuid)""",
    scope | {"at": datetime.now(UTC), "u": str(user_id)},
  )
  if marked.error is not None:
    log.error("pos day booked mark failed; the voucher link stands", error=db_message(marked.error), dayId=day_id, entryId=draft_id)

  underlag_id = await _archive_day_report(session, company, user_id, day=day, connection=connection, entry=committed, input_=entry_input, log=log)
  outcome: dict[str, Any] = {
    "ok": True,
    "created": True,
    "data": {
      "journal_entry_id": draft_id,
      "voucher_series": committed.get("voucher_series"),
      "voucher_number": committed.get("voucher_number"),
      "entry_date": business_date,
      "business_date": business_date,
      "gross": day["gross"],
      "underlag_document_id": underlag_id,
    },
  }
  if underlag_id is None:
    outcome["warnings"] = [
      {
        "code": "POS_DAY_UNDERLAG_NOT_ARCHIVED",
        "message_sv": "Verifikatet bokfördes men dagsrapporten kunde inte arkiveras. Bifoga den från Kassarapporter.",
        "message_en": "The voucher was booked but the day report could not be archived. Attach it from the daily sales reports.",
      }
    ]
  return outcome
