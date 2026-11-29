"""src/lib/invoices/link-migrated-registration-vouchers.ts (invoicing.api.07): corroborate provider-named vouchers against
the imported journal (#1463).

A registration link requires the matching AP/AR amount. A dated Bokio cash-purchase reference on a paid SEK supplier
invoice delegates settlement to the guarded attachment RPC (api.invoices.attach_settlement_voucher) and keeps
registration_journal_entry_id empty.

An exact source entry date selects its fiscal year, including cross-year booking. Providers without one keep the
conservative invoice-date corridor. A series-less ref (Visma names the voucher number only) that several series carry
is narrowed by that corridor and then by the AP/AR amount; anything short of one survivor stays ambiguous. Duplicate,
reversed, open-source cash and amount-mismatched evidence is reported for review. No journal entry or line is written.

Inputs and reports keep the TS's camelCase keys ({invoiceId, kind, sourceVoucher, refNotFetched, invoiceDate,
totalSek, currencyCode, invoiceNumber, settlement}); the AP/AR nets are summed in the TS's doubles through roundOre.
"""

import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import entry_lines
from api.bookkeeping.rows import pg_error_message
from api.common.js_json import js_number
from api.common.pdf.number_text import js_date_parse_ms
from api.documents import voucher_ref_resolver as resolver
from api.documents.voucher_ref_resolver import FiscalPeriodRow, VoucherIndex, VoucherRow
from api.invoices import attach_settlement_voucher
from api.money import ORE_TOLERANCE, round_ore_double, to_double

log = structlog.get_logger("link-migrated-registration-vouchers")

type MigratedInvoiceKind = Literal["supplier", "customer"]
type RegistrationLinkOutcome = Literal["linked", "noRef", "refNotFetched", "unresolved", "ambiguous", "amountMismatch", "alreadyLinked"]

_OUTCOMES: tuple[RegistrationLinkOutcome, ...] = ("linked", "noRef", "refNotFetched", "unresolved", "ambiguous", "amountMismatch", "alreadyLinked")

AP_ACCOUNT_PREFIX = "244"
"""BAS 2440-2449 Leverantörsskulder: the registration voucher credits it."""
AR_ACCOUNT_PREFIX = "151"
"""BAS 1510-1519 Kundfordringar: the registration voucher debits it."""
_ID_CHUNK = 200
"""Accounted chunked its `.in()` id filters for PostgREST's URL length; kept so the read pattern matches."""

ENTRY_DATE_DAYS_BEFORE = 14
ENTRY_DATE_DAYS_AFTER = 90
"""How far a registration voucher may be dated from its invoice. Visma and Fortnox default the booking date to the
invoice date; a late-booked supplier invoice lands within a few weeks, a pre-dated one a few days earlier. A voucher a
year away is the previous year's same-numbered one."""

_MS_PER_DAY = 86_400_000
_ORE_TOL = to_double(ORE_TOLERANCE)


def _js_round(v: float) -> int:
  # Math.round on a whole-day quotient of two day-aligned times: exact halves cannot occur.
  return math.floor(v + 0.5)


def _days_between(from_: str, to: str) -> int | None:
  """Whole days from `from_` to `to` (negative when `to` is earlier), or None for unparsable input."""
  a = js_date_parse_ms(from_[:10])
  b = js_date_parse_ms(to[:10])
  if a is None or b is None:
    return None
  return _js_round((b - a) / _MS_PER_DAY)


def _empty_counts() -> dict[str, int]:
  return {"scanned": 0, **dict.fromkeys(_OUTCOMES, 0)}


def _is_finite_number(value: Any) -> bool:
  """`typeof value === 'number' && Number.isFinite(value)`."""
  return isinstance(value, int | float | Decimal) and not isinstance(value, bool) and math.isfinite(to_double(value))


def _is_positive_integer(value: Any) -> bool:
  """`Number.isInteger(value) && value > 0`."""
  if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
    return False
  f = to_double(value)
  return math.isfinite(f) and f == math.floor(f) and f > 0


def _num(value: Any) -> float:
  """`Number(value ?? 0)` on a numeric column."""
  return 0.0 if value is None else to_double(value)


def _check_entry_date(row: VoucherRow, input_: Mapping[str, Any]) -> dict[str, Any]:
  """The verifikat must be dated near the invoice: a same-numbered voucher a year away is the previous year's, and the
  amount check alone does not reliably tell them apart."""
  source = input_.get("sourceVoucher") or {}
  if source.get("date"):
    if row["entry_date"] == source["date"]:
      return {"outcome": "resolved", "entryId": row["id"]}
    return {"outcome": "unresolved", "reason": "source and imported voucher dates differ"}
  invoice_date = input_["invoiceDate"]
  days = _days_between(invoice_date, row["entry_date"])
  if days is None:
    return {"outcome": "unresolved", "reason": f"verifikat date {row['entry_date']} or invoice date {invoice_date} is unreadable"}
  if days < -ENTRY_DATE_DAYS_BEFORE or days > ENTRY_DATE_DAYS_AFTER:
    where = f"{-days} days before" if days < 0 else f"{days} days after"
    return {
      "outcome": "unresolved",
      "reason": f"verifikat is dated {row['entry_date']}, {where} the invoice date {invoice_date}: outside the "
      + f"{ENTRY_DATE_DAYS_BEFORE}/{ENTRY_DATE_DAYS_AFTER}-day corridor, likely another year's voucher",
    }
  return {"outcome": "resolved", "entryId": row["id"]}


def _resolve_input(index: VoucherIndex, periods: Sequence[FiscalPeriodRow], input_: Mapping[str, Any]) -> dict[str, Any]:
  """One invoice's ref against the company's migrated verifikat, scoped to the fiscal year of the reference date and
  to the date corridor around the invoice. Series-less refs (a bare "329") search every series in that year: one hit
  is checked against the corridor, several are narrowed by it and the survivors go to the amount check."""
  ref = input_.get("sourceVoucher")
  if not ref or not _is_positive_integer(ref.get("number")):
    if input_.get("refNotFetched"):
      return {"outcome": "refNotFetched", "reason": "provider detail payload not fetched (hydration budget or failure): voucher unknown"}
    return {"outcome": "noRef", "reason": "provider reported no booking voucher"}

  number = int(to_double(ref["number"]))
  invoice_date = input_.get("invoiceDate")
  reference_date = ref.get("date") if ref.get("date") is not None else invoice_date
  period_id = resolver.period_id_for_date(periods, reference_date) if reference_date else None
  if not period_id:
    return {"outcome": "unresolved", "reason": f"no fiscal period covers invoice date {invoice_date or '(none)'}"}

  series = ref.get("series")
  if series is None:
    hits = [v for v in index.by_number.get(number, []) if v["fiscal_period_id"] == period_id]
    if len(hits) == 1:
      return _check_entry_date(hits[0], input_)
    if len(hits) == 0:
      return {"outcome": "unresolved", "reason": f"no migrated verifikat carries source number {number} in that fiscal year"}
    # A ledger with several series (kundfakturor in K, their payments in I) carries the same number more than once a
    # year. The payment voucher sits weeks later and books the receivable on the other side, so the date corridor and
    # then the AP/AR amount single out the registration.
    dated = [v for v in hits if _check_entry_date(v, input_)["outcome"] == "resolved"]
    if len(dated) == 1:
      return {"outcome": "resolved", "entryId": dated[0]["id"]}
    if len(dated) == 0:
      return {"outcome": "unresolved", "reason": f"source number {number} matches {len(hits)} series in that fiscal year, none dated with the invoice"}
    return {
      "outcome": "candidates",
      "entryIds": [v["id"] for v in dated],
      "reason": f"source number {number} matches {len(dated)} series dated with the invoice",
    }

  entry_id = resolver.resolve_dated_ref(index, periods, {"series": series, "number": number, "date": reference_date})
  if entry_id:
    # resolve_dated_ref hands back the id; the row (with its entry_date) sits in the period-agnostic index.
    row = next((v for v in index.by_source_ref.get(resolver.source_ref_key(series, number), []) if v["id"] == entry_id), None)
    if row is None:
      return {"outcome": "unresolved", "reason": f"source ref {series}{number} resolved to an entry the index does not carry"}
    return _check_entry_date(row, input_)

  if resolver.voucher_key(period_id, series, number) in index.ambiguous_period_keys:
    return {"outcome": "ambiguous", "reason": f"source ref {series}{number} is carried by more than one verifikat in that fiscal year"}
  return {"outcome": "unresolved", "reason": f"no migrated verifikat carries source ref {series}{number} in that fiscal year"}


def _chunks(ids: list[str]) -> list[list[str]]:
  return [ids[i : i + _ID_CHUNK] for i in range(0, len(ids), _ID_CHUNK)]


async def _fetch_entries(session: AsyncSession, company_id: str, ids: list[str]) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT CAST(id AS text) AS id, status, CAST(reversed_by_id AS text) AS reversed_by_id
      FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) ORDER BY id ASC
    """),
    {"c": company_id, "ids": ids},
  )
  return [dict(r) for r in rows.mappings().all()]


async def _fetch_supplier_references(session: AsyncSession, company_id: str, ids: list[str]) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT CAST(id AS text) AS id, CAST(registration_journal_entry_id AS text) AS registration_journal_entry_id
      FROM supplier_invoices WHERE company_id = CAST(:c AS uuid) AND registration_journal_entry_id = ANY(CAST(:ids AS uuid[])) ORDER BY id ASC
    """),
    {"c": company_id, "ids": ids},
  )
  return [dict(r) for r in rows.mappings().all()]


async def _fetch_customer_references(session: AsyncSession, company_id: str, ids: list[str]) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT CAST(id AS text) AS id, CAST(journal_entry_id AS text) AS journal_entry_id
      FROM invoices WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[])) ORDER BY id ASC
    """),
    {"c": company_id, "ids": ids},
  )
  return [dict(r) for r in rows.mappings().all()]


async def _link(session: AsyncSession, company_id: str, kind: str, invoice_id: str, entry_id: str) -> bool:
  """The registration link, from NULL only: the IS NULL guard makes the write a no-op when the row gained a link since
  it was read, and RETURNING is how that no-op becomes visible."""
  table, column = ("supplier_invoices", "registration_journal_entry_id") if kind == "supplier" else ("invoices", "journal_entry_id")
  try:
    rows = await session.execute(
      text(f"""
        UPDATE {table} SET {column} = CAST(:je AS uuid)
        WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND {column} IS NULL
        RETURNING id
      """),
      {"je": entry_id, "id": invoice_id, "c": company_id},
    )
  except DBAPIError as error:
    raise RuntimeError(f"Failed to link {kind} invoice {invoice_id} to verifikat {entry_id}: {pg_error_message(error)}") from error
  return len(rows.all()) > 0


async def link_migrated_registration_vouchers(
  session: AsyncSession, *, company_id: UUID | str, invoices: Sequence[Mapping[str, Any]], bounded: bool = False, dry_run: bool = False
) -> dict[str, Any]:
  """Link every input whose ref resolves to exactly one posted, unclaimed, amount-corroborated verifikat. Returns the
  counts (scanned, linked, noRef, refNotFetched, unresolved, ambiguous, amountMismatch, alreadyLinked) and `reports`."""
  company = str(company_id)
  counts = _empty_counts()
  reports: list[dict[str, Any]] = []

  def report(input_: Mapping[str, Any], outcome: RegistrationLinkOutcome, reason: str, journal_entry_id: str | None = None) -> None:
    counts[outcome] += 1
    entry: dict[str, Any] = {
      "invoiceId": input_["invoiceId"],
      "kind": input_["kind"],
      "invoiceNumber": input_.get("invoiceNumber"),
      "outcome": outcome,
      "reason": reason,
    }
    if journal_entry_id:
      entry["journalEntryId"] = journal_entry_id
    reports.append(entry)

  counts["scanned"] = len(invoices)
  if not invoices:
    return {**counts, "reports": reports}

  # 1. The company's migrated verifikat and fiscal years, indexed once. A bounded worker batch reads only its own
  #    source numbers instead of the company's entire ledger.
  if bounded:
    numbers = [
      int(to_double(i["sourceVoucher"]["number"])) for i in invoices if i.get("sourceVoucher") and _is_positive_integer(i["sourceVoucher"].get("number"))
    ]
    vouchers = await resolver.fetch_vouchers_for_numbers(session, company, numbers)
  else:
    vouchers = await resolver.fetch_source_ref_vouchers(session, company)
  periods = await resolver.fetch_fiscal_periods(session, company)
  index = resolver.build_voucher_index(vouchers)

  # 2. Resolve refs in memory. Two inputs landing on one verifikat is a contest neither side can win without guessing:
  #    both stay NULL.
  resolved: list[tuple[Mapping[str, Any], str]] = []
  contested: list[tuple[Mapping[str, Any], list[str], str]] = []
  claimants: dict[str, list[Mapping[str, Any]]] = {}

  def claim(input_: Mapping[str, Any], entry_id: str) -> None:
    resolved.append((input_, entry_id))
    claimants.setdefault(entry_id, []).append(input_)

  for input_ in invoices:
    resolution = _resolve_input(index, periods, input_)
    if resolution["outcome"] == "candidates":
      contested.append((input_, resolution["entryIds"], resolution["reason"]))
      continue
    if resolution["outcome"] != "resolved":
      report(input_, resolution["outcome"], resolution["reason"])
      continue
    claim(input_, resolution["entryId"])

  if not resolved and not contested:
    return {**counts, "reports": reports}

  entry_ids = list(dict.fromkeys([*claimants.keys(), *(i for _, ids, _ in contested for i in ids)]))

  # 3. Corroboration reads: entry status, the AP/AR lines and the invoices already pointing at these entries; all
  #    company-scoped.
  entries_by_id: dict[str, dict[str, Any]] = {}
  for ids in _chunks(entry_ids):
    for row in await _fetch_entries(session, company, ids):
      entries_by_id[row["id"]] = row

  lines = await entry_lines.fetch_lines_by_entry_ids(session, entry_ids, "journal_entry_id, account_number, debit_amount, credit_amount")
  ap_net_credit: dict[str, float] = {}
  ar_net_debit: dict[str, float] = {}
  bank_net_credit: dict[str, float] = {}
  for line in lines:
    account = str(line.get("account_number") or "")
    entry_id = str(line["journal_entry_id"])
    debit = _num(line.get("debit_amount"))
    credit = _num(line.get("credit_amount"))
    if account.startswith("19"):
      bank_net_credit[entry_id] = round_ore_double(bank_net_credit.get(entry_id, 0.0) + credit - debit)
    if account.startswith(AP_ACCOUNT_PREFIX):
      ap_net_credit[entry_id] = round_ore_double(ap_net_credit.get(entry_id, 0.0) + credit - debit)
    if account.startswith(AR_ACCOUNT_PREFIX):
      ar_net_debit[entry_id] = round_ore_double(ar_net_debit.get(entry_id, 0.0) + debit - credit)

  # 3b. Several dated candidates for one series-less ref: the verifikat that books the invoice total on the AP/AR side
  #     is the registration voucher. A payment voucher with the same number nets the other way and drops out; two
  #     registrations with the total stay ambiguous.
  for input_, ids, reason in contested:
    total = input_.get("totalSek")
    expected = round_ore_double(to_double(total)) if _is_finite_number(total) else None
    booked_map = ap_net_credit if input_["kind"] == "supplier" else ar_net_debit
    corroborated = [] if expected is None else [i for i in ids if (net := booked_map.get(i)) is not None and abs(net - expected) <= _ORE_TOL]
    if len(corroborated) != 1:
      report(input_, "ambiguous", f"{reason}; {len(corroborated)} of them carry the invoice total")
      continue
    claim(input_, corroborated[0])
  if not resolved:
    return {**counts, "reports": reports}

  # Invoice ids already referencing each entry, on either register.
  referenced_by: dict[str, list[str]] = {}
  for ids in _chunks(entry_ids):
    for row in await _fetch_supplier_references(session, company, ids):
      if row["registration_journal_entry_id"]:
        referenced_by.setdefault(row["registration_journal_entry_id"], []).append(row["id"])
    for row in await _fetch_customer_references(session, company, ids):
      if row["journal_entry_id"]:
        referenced_by.setdefault(row["journal_entry_id"], []).append(row["id"])

  # 4. Decide and write, one invoice at a time, from NULL only.
  for input_, entry_id in resolved:
    contest = claimants.get(entry_id, [])
    if len(contest) > 1:
      report(input_, "ambiguous", f"{len(contest)} migrated invoices resolve to the same verifikat")
      continue

    entry = entries_by_id.get(entry_id)
    if entry is None:
      # Resolved from the company's own index, so a vanished row or a scope mismatch: nothing safe to link.
      report(input_, "unresolved", "verifikat not found in this company")
      continue
    if entry["status"] != "posted" or entry.get("reversed_by_id"):
      report(input_, "unresolved", "verifikat has been reversed (storno)" if entry.get("reversed_by_id") else f"verifikat is {entry['status']}, not posted")
      continue

    holders = referenced_by.get(entry_id, [])
    if str(input_["invoiceId"]) in holders:
      report(input_, "alreadyLinked", "invoice already links this verifikat", entry_id)
      continue
    if holders:
      report(input_, "alreadyLinked", "verifikat is already the registration voucher of another invoice", entry_id)
      continue

    total = input_.get("totalSek")
    if not _is_finite_number(total):
      report(input_, "amountMismatch", "invoice has no SEK total to corroborate against")
      continue
    expected = round_ore_double(to_double(total))
    is_supplier = input_["kind"] == "supplier"
    booked = ap_net_credit.get(entry_id) if is_supplier else ar_net_debit.get(entry_id)
    side = "net credit on 244x" if is_supplier else "net debit on 151x"
    if booked is None:
      settlement = input_.get("settlement")
      source = input_.get("sourceVoucher") or {}
      if is_supplier and settlement and source.get("date"):
        cash = bank_net_credit.get(entry_id)
        if not settlement.get("sourcePaid"):
          report(input_, "unresolved", "source invoice is open but names a cash-purchase voucher")
          continue
        if input_.get("currencyCode") != "SEK" or expected <= 0 or cash is None or abs(cash - expected) > _ORE_TOL:
          report(input_, "amountMismatch", "cash-purchase voucher does not corroborate the SEK invoice total")
          continue
        attached = await attach_settlement_voucher.attach_supplier_invoice_settlement_voucher(
          session,
          {
            "companyId": company,
            "userId": settlement["userId"],
            "supplierInvoiceId": input_["invoiceId"],
            "journalEntryId": entry_id,
            "dryRun": dry_run,
            "notes": "Bokio source invoice reference",
          },
        )
        if not attached["ok"]:
          report(input_, "alreadyLinked" if attached.get("code") == "ATTACH_SI_SETTLEMENT_ALREADY_LINKED" else "unresolved", attached.get("code"), entry_id)
        else:
          report(input_, "linked", "would attach settlement evidence (dry run)" if dry_run else "settlement evidence attached", entry_id)
          reports[-1]["linkType"] = "settlement"
        continue
      # No AP/AR line at all: the provider named a voucher that is not a registration voucher for this kind of invoice
      # (a kontantmetod company books on payment, Dr cost / Cr bank, and may still name that voucher).
      account = "244x" if is_supplier else "151x"
      report(input_, "unresolved", f"verifikat has no {account} line: not a registration voucher (kontantmetod or payment voucher)")
      continue
    if abs(booked - expected) > _ORE_TOL:
      currency_code = input_.get("currencyCode")
      currency = ("SEK" if currency_code is None else currency_code).upper()
      base = f"{side} is {js_number(booked)} but the invoice total is {js_number(expected)} SEK"
      report(
        input_,
        "amountMismatch",
        f"{base}; the invoice is in {currency}, its SEK total uses our rate index and the source booked at its own rate, so the amounts are not corroborated"
        if currency != "SEK"
        else base,
      )
      continue

    if dry_run:
      report(input_, "linked", "would link (dry run)", entry_id)
      continue

    if not await _link(session, company, input_["kind"], str(input_["invoiceId"]), entry_id):
      report(input_, "alreadyLinked", "invoice already carried a registration link", entry_id)
      continue
    report(input_, "linked", "registration voucher linked", entry_id)

  log.info("registration voucher linking complete", companyId=company, dryRun=dry_run, **counts)
  return {**counts, "reports": reports}
