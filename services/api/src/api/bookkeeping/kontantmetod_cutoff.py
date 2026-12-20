"""Kontantmetoden year-end cut-off (port of lib/core/bookkeeping/kontantmetod-cutoff.ts and
kontantmetod-cutoff-suspension.ts, both whole).

The assessment half (the constants, hasIncompleteKontantmetodCutoffPair, distributeOre, signedLine, buildCutoffLines,
cutoffLinesEqual, inspectKontantmetodCutoffPostings, reverseLines, nextDay, undatedSettlementsNote,
sortedCutoffCollection, cutoffCollectionsEqual, collectKontantmetodCutoff, assessKontantmetodCutoff) was ported early
by bookkeeping.api.01 for the year-end readiness check; the writer half (cutoffPreviewFingerprint, buildCutoffNote,
KontantmetodCutoffPartialError, KontantmetodCutoffMarkerError, recordCutoffMarker, assertReversalPeriodPostable,
postKontantmetodCutoff) by bookkeeping.api.10. Posting is suspended anyway (#3440): the callers check
is_kontantmetod_cutoff_suspended first.

Under kontantmetoden (bokslutsmetoden) open customer and supplier invoices never reach 1510 / 2440 during the year,
but BFL 5 kap 2 § requires them booked at räkenskapsårets utgång: two aggregate verifikat (fordringar, skulder) on
the last day, each reversed on the first day of the next period. Money is the TS's doubles; the line math runs in
whole öre so a verifikat balances.
"""

import hashlib
import math
from dataclasses import dataclass, field, replace
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, period_service
from api.bookkeeping.rows import pg_error_message, pg_row
from api.bookkeeping.service import get_revenue_account
from api.bookkeeping.vat_entries import (
  generate_reverse_charge_purchase_lines,
  is_reverse_charge_basis_account,
  resolve_reverse_charge_rate,
  reverse_charge_kind_for_supplier_type,
)
from api.common.dates import add_days_iso
from api.common.js_json import js_number, js_stringify, utf16_sort_key
from api.common.port_stub import PortStub
from api.common.structured_errors import get_error_entry
from api.common.zod import js_trim
from api.invoices import service as invoicing
from api.money import js_math_round, round_ore_double
from api.reports import service as reports

log = structlog.get_logger("kontantmetod-cutoff")

ORE_TOLERANCE = 0.005

# ── kontantmetod-cutoff-suspension.ts ──────────────────────────────────────────────────────────────────────────────

KONTANTMETOD_CUTOFF_SUSPENDED_CODE = "KONTANTMETOD_CUTOFF_SUSPENDED"


def is_kontantmetod_cutoff_suspended() -> bool:
  """True while posting a kontantmetoden cut-off is refused (#3440)."""
  return True


def kontantmetod_cutoff_suspended_message_sv() -> str:
  """The registry's message_sv for KONTANTMETOD_CUTOFF_SUSPENDED: every surface says the same sentence."""
  entry = get_error_entry(KONTANTMETOD_CUTOFF_SUSPENDED_CODE)
  return entry.message_sv if entry is not None else KONTANTMETOD_CUTOFF_SUSPENDED_CODE


# ── kontantmetod-cutoff.ts ─────────────────────────────────────────────────────────────────────────────────────────

# Vilande utgående moms per VAT treatment; rates outside 25/12/6 carry no Swedish output moms.
VILANDE_OUTPUT_VAT_ACCOUNTS: dict[str, str] = {"standard_25": "2618", "reduced_12": "2628", "reduced_6": "2638"}
# Vilande ingående moms: one account for every rate.
VILANDE_INPUT_VAT_ACCOUNT = "2648"
RECEIVABLES_ACCOUNT = "1510"
PAYABLES_ACCOUNT = "2440"

# Grundbok text for the four cut-off verifikat. DISPLAY ONLY: what a cut-off verifikat IS lives in
# kontantmetod_cutoff_entries.kind.
KONTANTMETOD_CUTOFF_DESCRIPTIONS = {
  "receivable": "Kundfordringar vid bokslut (kontantmetoden)",
  "receivableReversal": "Vändning kundfordringar bokslut (kontantmetoden)",
  "payable": "Leverantörsskulder vid bokslut (kontantmetoden)",
  "payableReversal": "Vändning leverantörsskulder bokslut (kontantmetoden)",
}

type KontantmetodCutoffKind = Literal["receivable", "receivable_reversal", "payable", "payable_reversal"]

_CUTOFF_DESCRIPTION_BY_KIND: dict[str, str] = {
  "receivable": KONTANTMETOD_CUTOFF_DESCRIPTIONS["receivable"],
  "receivable_reversal": KONTANTMETOD_CUTOFF_DESCRIPTIONS["receivableReversal"],
  "payable": KONTANTMETOD_CUTOFF_DESCRIPTIONS["payable"],
  "payable_reversal": KONTANTMETOD_CUTOFF_DESCRIPTIONS["payableReversal"],
}

_SUPPLIER_TYPES = ("eu_business", "non_eu_business", "swedish_business")


@dataclass
class CutoffReceivable:
  """A customer invoice still outstanding at period end. Amounts are SEK."""

  id: str
  reference: str
  vat_treatment: str
  # Outstanding INCLUDING moms at period end, and its moms share.
  outstanding: float
  vat: float
  goods_delivery_country: str | None = None


@dataclass
class CutoffPayable:
  """A supplier invoice still outstanding at period end. Amounts are SEK."""

  id: str
  reference: str
  outstanding: float
  vat: float
  # Net expense split across BAS accounts as weights: [{account, amount}].
  net_by_account: list[dict[str, Any]] = field(default_factory=list)
  reverse_charge: bool = False
  # [{rate, base, nonBasisBase, supplierType}]
  reverse_charge_groups: list[dict[str, Any]] | None = None


@dataclass
class CutoffLines:
  receivable_lines: list[dict[str, Any]]
  payable_lines: list[dict[str, Any]]
  receivable_total: float
  payable_total: float


@dataclass
class KontantmetodCutoffPostingStatus:
  complete: bool
  has_any: bool
  receivable_entry_id: str | None
  receivable_reversal_id: str | None
  payable_entry_id: str | None
  payable_reversal_id: str | None
  missing: list[str]
  duplicates: list[str]


@dataclass
class CutoffCollection:
  receivables: list[CutoffReceivable]
  payables: list[CutoffPayable]
  # Invoices whose vat_treatment is missing (never guessed at).
  unknown_vat_treatment: list[str]
  # Invoices carrying moms on a treatment that cannot have Swedish output moms.
  stray_vat_on_zero_rate: list[str]
  # Settled with neither a payment row nor paid_at: their period-end state is an assumption.
  undated_settlements: list[str]


@dataclass
class KontantmetodCutoffAssessment:
  collection: CutoffCollection
  lines: CutoffLines
  postings: KontantmetodCutoffPostingStatus


def has_incomplete_kontantmetod_cutoff_pair(status: KontantmetodCutoffPostingStatus, lines: CutoffLines) -> bool:
  receivable_partial = len(lines.receivable_lines) > 0 and bool(status.receivable_entry_id) != bool(status.receivable_reversal_id)
  payable_partial = len(lines.payable_lines) > 0 and bool(status.payable_entry_id) != bool(status.payable_reversal_id)
  return len(status.duplicates) > 0 or receivable_partial or payable_partial


def _to_ore(amount: float) -> int:
  """Math.round(roundOre(amount) * 100): through roundOre first, so exact halves with float drift round right."""
  return int(js_math_round(round_ore_double(float(amount)) * 100))


def _to_kronor(ore: int) -> float:
  return ore / 100


def distribute_ore(total_ore: int, weights: list[float]) -> list[int]:
  """Split `total_ore` across `weights` so the parts sum to exactly `total_ore` (largest remainder, in whole öre)."""
  if len(weights) == 0:
    return []
  if len(weights) == 1:
    return [total_ore]
  sign = -1 if total_ore < 0 else 1
  absolute_total = abs(total_ore)
  weight_sum = 0.0
  for w in weights:
    weight_sum += abs(w)
  # Degenerate input (all-zero weights): everything on the first bucket.
  if weight_sum == 0:
    return [total_ore if i == 0 else 0 for i in range(len(weights))]
  exact = [(abs(w) / weight_sum) * absolute_total for w in weights]
  floors = [math.floor(v) for v in exact]
  remainder = absolute_total - sum(floors)
  # Hand the leftover öre to the largest fractional parts first (a stable sort, as Array.prototype.sort is).
  order = sorted(((i, v - math.floor(v)) for i, v in enumerate(exact)), key=lambda p: -p[1])
  result = list(floors)
  for index, _ in order:
    if remainder <= 0:
      break
    result[index] += 1
    remainder -= 1
  return [v * sign for v in result]


def _signed_line(account_number: str, normal_side: Literal["debit", "credit"], signed_ore: int, line_description: str) -> dict[str, Any]:
  normal = signed_ore >= 0
  amount = _to_kronor(abs(signed_ore))
  debit = (normal_side == "debit") == normal
  return {
    "account_number": account_number,
    "debit_amount": amount if debit else 0,
    "credit_amount": 0 if debit else amount,
    "line_description": line_description,
  }


def build_cutoff_lines(receivables: list[CutoffReceivable], payables: list[CutoffPayable], entity_type: str) -> CutoffLines:
  """The cut-off verifikat lines (pure). Receivables: D 1510 / K 30xx + K 2618|2628|2638. Payables: D 4-6xxx + D 2648
  / K 2440, with the reverse-charge pair of each basis group."""
  receivable_lines: list[dict[str, Any]] = []
  payable_lines: list[dict[str, Any]] = []

  # ---- Fordringar ----
  revenue_by_account: dict[str, int] = {}
  output_vat_by_treatment: dict[str, int] = {}
  receivable_ore = 0
  for row in receivables:
    outstanding_ore = _to_ore(row.outstanding)
    if outstanding_ore == 0:
      continue
    vat_ore = _to_ore(row.vat)
    net_ore = outstanding_ore - vat_ore
    receivable_ore += outstanding_ore
    revenue_account = get_revenue_account(row.vat_treatment, entity_type, {"goods": bool(row.goods_delivery_country)})
    revenue_by_account[revenue_account] = revenue_by_account.get(revenue_account, 0) + net_ore
    if vat_ore != 0:
      output_vat_by_treatment[row.vat_treatment] = output_vat_by_treatment.get(row.vat_treatment, 0) + vat_ore

  if receivable_ore != 0:
    receivable_lines.append(_signed_line(RECEIVABLES_ACCOUNT, "debit", receivable_ore, "Kundfordringar vid räkenskapsårets utgång (kontantmetoden)"))
    for revenue_account, net_ore in revenue_by_account.items():
      if net_ore == 0:
        continue
      receivable_lines.append(_signed_line(revenue_account, "credit", net_ore, "Obetalda kundfakturor vid bokslut"))
    for treatment, vat_ore in output_vat_by_treatment.items():
      account = VILANDE_OUTPUT_VAT_ACCOUNTS.get(treatment)
      if not account:
        # Moms on a treatment with no vilande account is a data error: folded into revenue so the verifikat balances.
        log.warning("outstanding moms on a treatment with no vilande account; booked as revenue", treatment=treatment, ore=vat_ore)
        receivable_lines.append(_signed_line(get_revenue_account(treatment, entity_type), "credit", vat_ore, "Obetalda kundfakturor vid bokslut"))
        continue
      receivable_lines.append(_signed_line(account, "credit", vat_ore, "Utgående moms på obetald faktura vid bokslut"))

  # ---- Skulder ----
  expense_by_account: dict[str, int] = {}
  reverse_charge_by_group: dict[str, dict[str, Any]] = {}
  payable_ore = 0
  input_vat_ore = 0
  for row in payables:
    outstanding_ore = _to_ore(row.outstanding)
    if outstanding_ore == 0:
      continue
    # Reverse charge carries no charged moms on the invoice: its pair is built from the basis groups below.
    vat_ore = 0 if row.reverse_charge else _to_ore(row.vat)
    net_ore = outstanding_ore - vat_ore
    payable_ore += outstanding_ore
    input_vat_ore += vat_ore
    # No item detail: park the net on 6990 (the entry is reversed the next day).
    buckets = row.net_by_account if len(row.net_by_account) > 0 else [{"account": "6990", "amount": 1}]
    shares = distribute_ore(net_ore, [b["amount"] for b in buckets])
    for index, bucket in enumerate(buckets):
      share = shares[index]
      if share == 0:
        continue
      expense_by_account[bucket["account"]] = expense_by_account.get(bucket["account"], 0) + share
    for group in row.reverse_charge_groups or []:
      key = f"{group['supplierType']}:{js_number(group['rate'])}"
      current = reverse_charge_by_group.get(key) or {"rate": group["rate"], "baseOre": 0, "nonBasisBaseOre": 0, "supplierType": group["supplierType"]}
      current["baseOre"] += _to_ore(group["base"])
      current["nonBasisBaseOre"] += _to_ore(group["nonBasisBase"])
      reverse_charge_by_group[key] = current

  if payable_ore != 0:
    for account, net_ore in expense_by_account.items():
      if net_ore == 0:
        continue
      payable_lines.append(_signed_line(account, "debit", net_ore, "Obetalda leverantörsfakturor vid bokslut"))
    if input_vat_ore != 0:
      payable_lines.append(_signed_line(VILANDE_INPUT_VAT_ACCOUNT, "debit", input_vat_ore, "Ingående moms på obetald faktura vid bokslut"))
    for group in reverse_charge_by_group.values():
      if group["baseOre"] == 0:
        continue
      sign = -1 if group["baseOre"] < 0 else 1
      generated = generate_reverse_charge_purchase_lines(
        base=_to_kronor(abs(group["baseOre"])),
        rate=group["rate"],
        kind=reverse_charge_kind_for_supplier_type(group["supplierType"]),
        basis_base=_to_kronor(abs(group["nonBasisBaseOre"])),
      )
      for line in generated:
        normal_side: Literal["debit", "credit"] = "debit" if line["debit_amount"] > 0 else "credit"
        amount = line["debit_amount"] or line["credit_amount"]
        payable_lines.append(
          _signed_line(line["account_number"], normal_side, _to_ore(amount) * sign, line.get("line_description") or "Omvänd skattskyldighet vid bokslut")
        )
    payable_lines.append(_signed_line(PAYABLES_ACCOUNT, "credit", payable_ore, "Leverantörsskulder vid räkenskapsårets utgång (kontantmetoden)"))

  return CutoffLines(
    receivable_lines=receivable_lines,
    payable_lines=payable_lines,
    receivable_total=_to_kronor(abs(receivable_ore)),
    payable_total=_to_kronor(abs(payable_ore)),
  )


def _js_num(value: Any) -> float:
  """`Number(value ?? 0)`."""
  if value is None:
    return 0.0
  try:
    return float(value)
  except (TypeError, ValueError):
    return math.nan


def _comparable_lines(lines: list[dict[str, Any]]) -> list[str]:
  return sorted(
    ":".join(
      [
        line["account_number"],
        js_number(round_ore_double(_js_num(line.get("debit_amount")))),
        js_number(round_ore_double(_js_num(line.get("credit_amount")))),
      ]
    )
    for line in lines
  )


def cutoff_lines_equal(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> bool:
  return _comparable_lines(left) == _comparable_lines(right)


def reverse_lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """Swap every debit and credit: the vändning posted on day 1 of the new year."""
  return [
    {
      **line,
      "debit_amount": line["credit_amount"],
      "credit_amount": line["debit_amount"],
      "line_description": f"Vändning: {line.get('line_description') or ''}".strip(),
    }
    for line in lines
  ]


def next_day(date: str) -> str:
  """The day after `date`, ISO. Used to date the vändning."""
  return add_days_iso(date, 1)


async def inspect_kontantmetod_cutoff_postings(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: str,
  next_fiscal_period_id: str,
  period_end: str,
  expected: CutoffLines,
) -> KontantmetodCutoffPostingStatus:
  """Find a complete cut-off and its day-one reversals through their kontantmetod_cutoff_entries marker rows (never
  their grundbok text), matching exact account totals on top of the marker. A stornoed cut-off reads as absent."""
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text("""
              SELECT m.kind, e.id, e.fiscal_period_id, e.entry_date, e.status,
                     COALESCE((SELECT json_agg(json_build_object('account_number', l.account_number, 'debit_amount', l.debit_amount,
                                                                 'credit_amount', l.credit_amount))
                                 FROM journal_entry_lines l WHERE l.journal_entry_id = e.id), '[]'::json) AS lines
                FROM kontantmetod_cutoff_entries m
                JOIN journal_entries e ON e.id = m.journal_entry_id
               WHERE m.company_id = :c AND m.fiscal_period_id = CAST(:p AS text)::uuid
            """),
            {"c": str(company_id), "p": str(fiscal_period_id)},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    raise RuntimeError(f"Kontantmetodens bokslutsavgränsning kunde inte kontrolleras: {pg_error_message(e)}") from e

  posted: list[dict[str, Any]] = []
  for raw in rows:
    entry = pg_row(raw)
    if entry["status"] != "posted":
      continue
    if entry["fiscal_period_id"] not in (str(fiscal_period_id), str(next_fiscal_period_id)):
      continue
    posted.append(entry)

  missing: list[str] = []
  duplicates: list[str] = []

  def match_one(kind: str, period_id: str, lines: list[dict[str, Any]], expected_date: str) -> str | None:
    label = _CUTOFF_DESCRIPTION_BY_KIND[kind]
    candidates = [row for row in posted if row["kind"] == kind and row["fiscal_period_id"] == str(period_id)]
    if len(lines) == 0:
      if candidates:
        duplicates.append(label)
      return None
    exact = [row for row in candidates if row["entry_date"] == expected_date and cutoff_lines_equal(lines, row["lines"] or [])]
    if len(candidates) != 1 or len(exact) != 1:
      # Any marker with non-matching lines is a conflict, even when only one exists.
      if candidates:
        duplicates.append(label)
      missing.append(kind)
      return None
    return exact[0]["id"]

  receivable_entry_id = match_one("receivable", fiscal_period_id, expected.receivable_lines, period_end)
  receivable_reversal_id = match_one("receivable_reversal", next_fiscal_period_id, reverse_lines(expected.receivable_lines), next_day(period_end))
  payable_entry_id = match_one("payable", fiscal_period_id, expected.payable_lines, period_end)
  payable_reversal_id = match_one("payable_reversal", next_fiscal_period_id, reverse_lines(expected.payable_lines), next_day(period_end))

  return KontantmetodCutoffPostingStatus(
    complete=len(missing) == 0 and len(duplicates) == 0,
    has_any=len(posted) > 0,
    receivable_entry_id=receivable_entry_id,
    receivable_reversal_id=receivable_reversal_id,
    payable_entry_id=payable_entry_id,
    payable_reversal_id=payable_reversal_id,
    missing=missing,
    duplicates=duplicates,
  )


def undated_settlements_note(count: int, period_end: str) -> str | None:
  """The disclosure for undated settlements, one wording for the readiness warning and the staged cut-off."""
  if count <= 0:
    return None
  subject = "1 faktura saknar" if count == 1 else f"{count} fakturor saknar"
  assumption = "att den hade" if count == 1 else "att de hade"
  check = "att den inte betalades" if count == 1 else "att ingen av dem betalades"
  return (
    f"{subject} betalningsdatum: kontantmetodens bokslutsavgränsning antar {assumption} "
    + f"samma betalstatus per {period_end} som i dag. Kontrollera mot banken {check} efter {period_end}."
  )


def sorted_cutoff_collection(collection: CutoffCollection) -> CutoffCollection:
  return CutoffCollection(
    receivables=sorted(collection.receivables, key=lambda r: r.id),
    payables=sorted(
      (replace(row, net_by_account=sorted(row.net_by_account, key=lambda b: b["account"])) for row in collection.payables),
      key=lambda r: r.id,
    ),
    unknown_vat_treatment=sorted(collection.unknown_vat_treatment),
    stray_vat_on_zero_rate=sorted(collection.stray_vat_on_zero_rate),
    undated_settlements=sorted(collection.undated_settlements),
  )


def cutoff_collections_equal(left: CutoffCollection, right: CutoffCollection) -> bool:
  return sorted_cutoff_collection(left) == sorted_cutoff_collection(right)


def _resolve_header_sek(row: dict[str, Any], amount_key: str, sek_key: str) -> float:
  amount = _js_num(row.get(amount_key))
  sek_value = row.get(sek_key)
  sek = None if sek_value is None else _js_num(sek_value)
  if sek is not None and math.isfinite(sek) and (amount == 0 or sek != 0):
    return sek
  currency = str(row.get("currency") if row.get("currency") is not None else "SEK").upper()
  if currency == "SEK":
    return amount
  rate = _js_num(row.get("exchange_rate"))
  if math.isfinite(rate) and rate > 0:
    return round_ore_double(amount * rate)
  raise ValueError(f"Faktura {row.get('id') or ''} i {currency} saknar användbart SEK-belopp eller valutakurs")


def _error_message(err: BaseException) -> str:
  if isinstance(err, DBAPIError):
    return pg_error_message(err)
  return str(err) or "okänt fel"


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  async with session.begin_nested():
    return [pg_row(r) for r in (await session.execute(text(sql), params)).mappings().all()]


_INVOICES_SQL = """
  SELECT id, invoice_number, invoice_date, status, total, total_sek, vat_amount, vat_amount_sek, vat_treatment, delivery_country,
         credited_invoice_id, document_type, currency, exchange_rate, deduction_total, paid_amount, paid_at
    FROM invoices
   WHERE company_id = :c AND invoice_date <= CAST(:end AS text)::date
     AND status IN ('sent', 'overdue', 'partially_paid', 'paid', 'credited')
   ORDER BY id
"""

_SUPPLIER_INVOICES_SQL = """
  SELECT si.id, si.supplier_invoice_number, si.invoice_date, si.status, si.total, si.total_sek, si.vat_amount, si.vat_amount_sek,
         si.reverse_charge, si.is_credit_note, si.credited_invoice_id, si.currency, si.exchange_rate, si.remaining_amount, si.paid_at,
         s.supplier_type,
         COALESCE((SELECT json_agg(json_build_object('account_number', i.account_number, 'line_total', i.line_total,
                                                     'vat_rate', i.vat_rate, 'reverse_charge_rate', i.reverse_charge_rate)
                                   ORDER BY i.sort_order, i.id)
                     FROM supplier_invoice_items i WHERE i.supplier_invoice_id = si.id), '[]'::json) AS items
    FROM supplier_invoices si
    LEFT JOIN suppliers s ON s.id = si.supplier_id
   WHERE si.company_id = :c AND si.invoice_date <= CAST(:end AS text)::date
     AND si.status IN ('registered', 'approved', 'partially_paid', 'paid', 'credited')
   ORDER BY si.id
"""


async def collect_kontantmetod_cutoff(session: AsyncSession, company_id: UUID | str, period_start: str, period_end: str) -> CutoffCollection:
  """Every invoice still outstanding at `period_end`, payment-DATE based (the reskontra's as-of rule: payment rows,
  then paid_at, then the live state, which is an assumption listed in undated_settlements)."""
  params = {"c": str(company_id), "end": period_end}
  try:
    invoices = await _rows(session, _INVOICES_SQL, params)
    supplier_invoices = await _rows(session, _SUPPLIER_INVOICES_SQL, params)
  except PortStub:
    raise
  except Exception as e:
    raise RuntimeError("Kontantmetodens bokslutsavgränsning kunde inte läsa reskontran: " + _error_message(e)) from e

  try:
    invoice_payments = await reports.fetch_payments_as_of(session, "invoice_payments", "invoice_id", company_id, period_end)
    supplier_payments = await reports.fetch_payments_as_of(session, "supplier_invoice_payments", "supplier_invoice_id", company_id, period_end)
  except PortStub:
    raise
  except Exception as e:
    raise RuntimeError("Kontantmetodens bokslutsavgränsning kunde inte läsa betalningar: " + _error_message(e)) from e

  # A kreditfaktura dated after period end settled its original only then: on the day the original was still open.
  try:
    customer_credited = await reports.fetch_credited_after(session, "invoices", company_id, period_end)
    supplier_credited = await reports.fetch_credited_after(session, "supplier_invoices", company_id, period_end)
  except PortStub:
    raise
  except Exception as e:
    raise RuntimeError("Kontantmetodens bokslutsavgränsning kunde inte läsa kreditfakturor: " + _error_message(e)) from e
  invoice_payments = {**invoice_payments, "creditedAfter": customer_credited}
  supplier_payments = {**supplier_payments, "creditedAfter": supplier_credited}

  receivables: list[CutoffReceivable] = []
  unknown_vat_treatment: list[str] = []
  stray_vat_on_zero_rate: list[str] = []
  undated_settlements: list[str] = []
  for row in invoices:
    document_type = row.get("document_type")
    if document_type and document_type != "invoice":
      continue
    total_own = _js_num(row.get("total"))
    total = _resolve_header_sek(row, "total", "total_sek")
    vat = _resolve_header_sek(row, "vat_amount", "vat_amount_sek")
    reference = row.get("invoice_number") if row.get("invoice_number") is not None else ""

    # ROT/RUT: the customer owes the total less the skattereduktion (one definition, lib/invoices/customer-share.ts).
    share_input = {"total": total_own, "deduction_total": _js_num(row.get("deduction_total"))}
    has_deduction = abs(share_input["deduction_total"]) > 0
    customer_share_own = float(invoicing.invoice_customer_share(share_input))
    # A credit note resting at 'credited' is the migration's inert copy of a kreditfaktura already netted into its
    # original's paid_amount: counting it again would book the credit twice.
    live_own = (
      0.0 if total_own < 0 and row.get("status") == "credited" else float(invoicing.invoice_customer_outstanding(share_input, _js_num(row.get("paid_amount"))))
    )
    as_of = reports.resolve_outstanding_as_of({"id": row["id"], "paid_at": row.get("paid_at")}, customer_share_own, live_own, invoice_payments, period_end)
    outstanding_own = float(as_of["outstanding"])
    if as_of["basis"] == "assumed" and abs(outstanding_own - customer_share_own) >= ORE_TOLERANCE:
      undated_settlements.append(reference or row["id"])
    if has_deduction:
      # Floored at zero on the invoice's own side, sign-aware so a credit note keeps its sign.
      outstanding_own = min(0.0, outstanding_own) if total_own < 0 else max(0.0, outstanding_own)
    outstanding = 0.0 if total_own == 0 else round_ore_double(total * (outstanding_own / total_own))
    if abs(outstanding) < ORE_TOLERANCE:
      continue

    # Never guess the treatment: collect and refuse.
    treatment = row.get("vat_treatment")
    if not treatment:
      unknown_vat_treatment.append(reference or row["id"])
      continue

    # The moms share scaled to the part still outstanding, on the CUSTOMER share.
    ratio = 0.0 if customer_share_own == 0 else outstanding_own / customer_share_own
    scaled_vat = round_ore_double(vat * ratio)
    if not VILANDE_OUTPUT_VAT_ACCOUNTS.get(treatment) and abs(scaled_vat) >= ORE_TOLERANCE:
      stray_vat_on_zero_rate.append(reference or row["id"])
      continue
    receivables.append(
      CutoffReceivable(
        id=row["id"],
        reference=reference,
        vat_treatment=treatment,
        goods_delivery_country=row.get("delivery_country"),
        outstanding=outstanding,
        vat=scaled_vat,
      )
    )

  payables: list[CutoffPayable] = []
  for row in supplier_invoices:
    sign = -1 if row.get("is_credit_note") else 1
    total_abs = abs(_js_num(row.get("total")))
    total_own = total_abs * sign
    total = abs(_resolve_header_sek(row, "total", "total_sek")) * sign
    vat = abs(_resolve_header_sek(row, "vat_amount", "vat_amount_sek")) * sign
    reference = row.get("supplier_invoice_number") if row.get("supplier_invoice_number") is not None else ""
    # The live outstanding the leverantörsreskontra reads: the maintained remaining_amount.
    as_of = reports.resolve_outstanding_as_of(
      {"id": row["id"], "paid_at": row.get("paid_at")}, total_abs, _js_num(row.get("remaining_amount")), supplier_payments, period_end
    )
    if as_of["basis"] == "assumed" and abs(float(as_of["outstanding"]) - total_abs) >= ORE_TOLERANCE:
      undated_settlements.append(reference or row["id"])
    outstanding_own = round_ore_double(float(as_of["outstanding"]) * sign)
    outstanding = 0.0 if total_own == 0 else round_ore_double(total * (outstanding_own / total_own))
    if abs(outstanding) < ORE_TOLERANCE:
      continue

    ratio = 0.0 if total_own == 0 else outstanding_own / total_own
    items = row.get("items") or []
    supplier_type = row.get("supplier_type")
    reverse_charge_groups: list[dict[str, Any]] | None = None
    if row.get("reverse_charge"):
      if str(supplier_type) not in _SUPPLIER_TYPES:
        name = row.get("supplier_invoice_number") if row.get("supplier_invoice_number") is not None else row["id"]
        raise ValueError(f"Leverantörsfaktura {name} med omvänd skattskyldighet saknar giltig leverantörstyp")
      groups: dict[float, dict[str, float]] = {}
      for item in items:
        rate = resolve_reverse_charge_rate(
          {
            "vat_rate": None if item.get("vat_rate") is None else _js_num(item["vat_rate"]),
            "reverse_charge_rate": None if item.get("reverse_charge_rate") is None else _js_num(item["reverse_charge_rate"]),
          }
        )
        item_base = 0.0 if total_own == 0 else round_ore_double(abs(_js_num(item.get("line_total"))) * abs(total / total_own) * ratio)
        current = groups.get(rate) or {"base": 0.0, "nonBasisBase": 0.0}
        current["base"] = round_ore_double(current["base"] + item_base)
        if not is_reverse_charge_basis_account(str(item.get("account_number") or "")):
          current["nonBasisBase"] = round_ore_double(current["nonBasisBase"] + item_base)
        groups[rate] = current
      reverse_charge_groups = [
        {"rate": rate, "base": group["base"] * sign, "nonBasisBase": group["nonBasisBase"] * sign, "supplierType": supplier_type}
        for rate, group in groups.items()
      ]
    payables.append(
      CutoffPayable(
        id=row["id"],
        reference=reference,
        outstanding=outstanding,
        vat=round_ore_double(vat * ratio),
        reverse_charge=bool(row.get("reverse_charge")),
        reverse_charge_groups=reverse_charge_groups,
        net_by_account=[{"account": item["account_number"], "amount": abs(_js_num(item.get("line_total")))} for item in items if item.get("account_number")],
      )
    )

  log.info(
    "collected kontantmetoden cut-off",
    companyId=str(company_id),
    periodStart=period_start,
    periodEnd=period_end,
    receivables=len(receivables),
    payables=len(payables),
    undatedSettlements=len(undated_settlements),
  )
  if unknown_vat_treatment:
    log.warning("invoices without vat_treatment excluded from the cut-off", companyId=str(company_id), count=len(unknown_vat_treatment))
  if stray_vat_on_zero_rate:
    log.warning("invoices with moms on a zero-rate treatment excluded from the cut-off", companyId=str(company_id), count=len(stray_vat_on_zero_rate))

  return CutoffCollection(
    receivables=receivables,
    payables=payables,
    unknown_vat_treatment=unknown_vat_treatment,
    stray_vat_on_zero_rate=stray_vat_on_zero_rate,
    undated_settlements=undated_settlements,
  )


async def assess_kontantmetod_cutoff(
  session: AsyncSession, company_id: UUID | str, period: dict[str, Any], next_fiscal_period_id: str, entity_type: str
) -> KontantmetodCutoffAssessment:
  """The period's cut-off collection, the lines it needs and whether they are posted (with their reversals)."""
  collection = sorted_cutoff_collection(await collect_kontantmetod_cutoff(session, company_id, period["period_start"], period["period_end"]))
  lines = build_cutoff_lines(collection.receivables, collection.payables, entity_type)
  postings = await inspect_kontantmetod_cutoff_postings(session, company_id, period["id"], next_fiscal_period_id, period["period_end"], lines)
  return KontantmetodCutoffAssessment(collection=collection, lines=lines, postings=postings)


# ── The staging fingerprint and the writer (bookkeeping.api.10) ─────────────────────────────────────────────────────


def _canonical_lines(lines: list[dict[str, Any]]) -> list[str]:
  return sorted(
    (
      js_stringify(
        {
          "account_number": line["account_number"],
          "debit_amount": round_ore_double(float(line["debit_amount"])),
          "credit_amount": round_ore_double(float(line["credit_amount"])),
          "line_description": line.get("line_description"),
        }
      )
      for line in lines
    ),
    key=utf16_sort_key,
  )


def _receivable_json(row: CutoffReceivable) -> dict[str, Any]:
  # The TS object as collectKontantmetodCutoff builds it, in its key order.
  return {
    "id": row.id,
    "reference": row.reference,
    "vatTreatment": row.vat_treatment,
    "goodsDeliveryCountry": row.goods_delivery_country,
    "outstanding": row.outstanding,
    "vat": row.vat,
  }


def _payable_json(row: CutoffPayable) -> dict[str, Any]:
  out: dict[str, Any] = {"id": row.id, "reference": row.reference, "outstanding": row.outstanding, "vat": row.vat, "reverseCharge": row.reverse_charge}
  # `reverseChargeGroups: undefined` is left out by JSON.stringify.
  if row.reverse_charge_groups is not None:
    out["reverseChargeGroups"] = [
      {"rate": g["rate"], "base": g["base"], "nonBasisBase": g["nonBasisBase"], "supplierType": g["supplierType"]} for g in row.reverse_charge_groups
    ]
  out["netByAccount"] = [{"account": b["account"], "amount": b["amount"]} for b in row.net_by_account]
  return out


def cutoff_preview_fingerprint(*, collection: CutoffCollection, lines: CutoffLines, entity_type: str, period_end: str) -> str:
  """sha256 (hex) over the exact preview and every input it was derived from: the sorted collection, the entity type,
  the period end, the vändning date and the canonical cut-off lines. A staged cut-off whose fingerprint no longer
  matches is stale."""
  sorted_collection = sorted_cutoff_collection(collection)
  payload = js_stringify(
    {
      "collection": {
        "receivables": [_receivable_json(r) for r in sorted_collection.receivables],
        "payables": [_payable_json(p) for p in sorted_collection.payables],
        "unknownVatTreatment": sorted_collection.unknown_vat_treatment,
        "strayVatOnZeroRate": sorted_collection.stray_vat_on_zero_rate,
        "undatedSettlements": sorted_collection.undated_settlements,
      },
      "entity_type": entity_type,
      "period_end": period_end,
      "reversal_date": next_day(period_end),
      "receivable_lines": _canonical_lines(lines.receivable_lines),
      "payable_lines": _canonical_lines(lines.payable_lines),
    }
  )
  return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_cutoff_note(label: str, references: list[str]) -> str:
  """The invoice references an aggregate verifikat covers, for its `notes` (BFL 5 kap 6-7 §: motpart and underlag
  must be traceable). Truncated past 50 references: the note is a pointer to the reskontra, not a replacement."""
  named = [ref for ref in references if ref and len(js_trim(ref)) > 0]
  if not named:
    return f"{label}: inga fakturanummer registrerade"
  limit = 50
  shown = ", ".join(named[:limit])
  rest = len(named) - min(len(named), limit)
  if rest > 0:
    return f"{label} ({len(named)} st): {shown} och {rest} till. " + "Fullständig specifikation finns i reskontran per bokslutsdagen."
  return f"{label} ({len(named)} st): {shown}"


@dataclass
class PostCutoffResult:
  # The posted verifikat (an engine Entry, or {"id": ...} for a pair an earlier run already posted).
  receivable_entry: dict[str, Any] | None = None
  receivable_reversal: dict[str, Any] | None = None
  payable_entry: dict[str, Any] | None = None
  payable_reversal: dict[str, Any] | None = None


class KontantmetodCutoffPartialError(Exception):
  """Part of the cut-off committed: `posted_ids` names what did (and the compensating storno, when it ran)."""

  name = "KontantmetodCutoffPartialError"

  def __init__(self, message: str, posted_ids: dict[str, str], cause: BaseException | None) -> None:
    super().__init__(message)
    self.message = message
    self.posted_ids = posted_ids
    self.cause = cause


class KontantmetodCutoffMarkerError(Exception):
  """A cut-off verifikat committed but could not be recorded as one."""

  name = "KontantmetodCutoffMarkerError"

  def __init__(self, message: str, cause: BaseException | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.cause = cause


async def record_cutoff_marker(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: str, kind: KontantmetodCutoffKind, journal_entry_id: str
) -> None:
  """Record what the writer just created. Never fails silently: an unmarked vändning is counted as new VAT activity
  in the next period's momsdeklaration, so the caller treats a failure here exactly like a failed vändning."""
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO kontantmetod_cutoff_entries (company_id, fiscal_period_id, kind, journal_entry_id)
          VALUES (:c, CAST(:p AS text)::uuid, :k, CAST(:e AS text)::uuid)
        """),
        {"c": str(company_id), "p": str(fiscal_period_id), "k": kind, "e": str(journal_entry_id)},
      )
  except DBAPIError as e:
    raise KontantmetodCutoffMarkerError(f"Bokslutsavgränsningen kunde inte märkas i redovisningen: {pg_error_message(e)}", e) from e


_NEXT_PERIOD_MISSING = "Kontantmetodens bokslutsavgränsning kräver att nästa räkenskapsår är upplagt: vändningen bokas första dagen på det nya året."


async def _assert_reversal_period_postable(session: AsyncSession, company_id: UUID | str, next_fiscal_period_id: str, reversal_date: str) -> None:
  """Assert the vändning can be posted BEFORE any cut-off entry exists: next period missing, closed or locked is a
  refusal that posts nothing, leaving the compensating storno a genuine last resort."""
  if not next_fiscal_period_id:
    raise ValueError(_NEXT_PERIOD_MISSING)
  try:
    period = await period_service.fetch_period(session, company_id, next_fiscal_period_id)
  except DBAPIError:
    period = None
  if period is None:
    raise ValueError(_NEXT_PERIOD_MISSING)
  if period["is_closed"] or period["locked_at"]:
    raise ValueError("Nästa räkenskapsår är stängt eller låst: vändningen av bokslutsavgränsningen kan inte bokföras. Lås upp perioden och försök igen.")
  if reversal_date < period["period_start"] or reversal_date > period["period_end"]:
    raise ValueError(f"Vändningsdatumet {reversal_date} ligger utanför nästa räkenskapsår: kontrollera periodernas datum.")


async def _create_entry(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: dict[str, Any]) -> dict[str, Any]:
  # Each verifikat is its own savepoint, as each was its own RPC in the TS: a refused one leaves the transaction usable
  # for the compensating storno.
  async with session.begin_nested():
    return await engine.create_journal_entry(session, company_id, user_id, input_)


async def _reverse_entry(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, entry_id: str, reversal_date: str) -> dict[str, Any]:
  async with session.begin_nested():
    return await engine.reverse_entry(session, company_id, user_id, entry_id, reversal_date)


async def post_kontantmetod_cutoff(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  *,
  fiscal_period_id: str,
  next_fiscal_period_id: str,
  period_end: str,
  receivables: list[CutoffReceivable],
  payables: list[CutoffPayable],
  entity_type: str,
  unknown_vat_treatment: list[str] | None = None,
  stray_vat_on_zero_rate: list[str] | None = None,
) -> PostCutoffResult:
  """Post the cut-off verifikat and their vändningar.

  Refuses outright unless the vändning can be posted and every invoice has a known, consistent vat_treatment: a
  cut-off without its vändning leaves 1510/2440 permanently inflated and makes every new-year payment double-book.
  If a vändning (or a marker) still fails after its cut-off committed, the cut-off is stornoed through
  reverse_entry (BFL 5 kap 5 §: posted entries are never edited or deleted) and KontantmetodCutoffPartialError is
  raised."""
  if unknown_vat_treatment:
    raise ValueError(
      f"{len(unknown_vat_treatment)} fakturor saknar momsinställning och kan inte tas med i bokslutsavgränsningen: "
      + f"{', '.join(unknown_vat_treatment[:10])}. Komplettera fakturorna och kör om."
    )
  if stray_vat_on_zero_rate:
    raise ValueError(
      f"{len(stray_vat_on_zero_rate)} fakturor har moms trots en momsfri momsinställning (export, omvänd betalningsskyldighet eller undantagen) "
      + "och kan inte tas med i bokslutsavgränsningen: "
      + f"{', '.join(stray_vat_on_zero_rate[:10])}. Rätta fakturorna och kör om."
    )

  built = build_cutoff_lines(receivables, payables, entity_type)
  receivable_lines, payable_lines = built.receivable_lines, built.payable_lines
  reversal_date = next_day(period_end)
  result = PostCutoffResult()
  if not receivable_lines and not payable_lines:
    return result

  await _assert_reversal_period_postable(session, company_id, next_fiscal_period_id, reversal_date)

  # The TS summed the line amounts as doubles, left to right.
  receivable_total = 0.0
  for line in receivable_lines:
    receivable_total += line["debit_amount"]
  payable_total = 0.0
  for line in payable_lines:
    payable_total += line["credit_amount"]
  expected = CutoffLines(receivable_lines=receivable_lines, payable_lines=payable_lines, receivable_total=receivable_total, payable_total=payable_total)
  existing = await inspect_kontantmetod_cutoff_postings(session, company_id, fiscal_period_id, next_fiscal_period_id, period_end, expected)
  if has_incomplete_kontantmetod_cutoff_pair(existing, expected):
    raise ValueError(
      "Kontantmetodens bokslutsavgränsning är delvis eller dubbelt bokförd för perioden. Kontrollera och rätta verifikaten innan du försöker igen."
    )

  if existing.receivable_entry_id and existing.receivable_reversal_id:
    result.receivable_entry = {"id": existing.receivable_entry_id}
    result.receivable_reversal = {"id": existing.receivable_reversal_id}
  if existing.payable_entry_id and existing.payable_reversal_id:
    result.payable_entry = {"id": existing.payable_entry_id}
    result.payable_reversal = {"id": existing.payable_reversal_id}

  async def post_pair(lines: list[dict[str, Any]], label: str, references: list[str]) -> tuple[dict[str, Any], dict[str, Any]]:
    """A cut-off/vändning pair, each verifikat marked as what it is. On a vändning failure, or a failure to record
    either marker, the cut-off is stornoed so the pair is all-or-nothing from the ledger's point of view."""
    is_receivable = label == "Kundfordringar"
    description = KONTANTMETOD_CUTOFF_DESCRIPTIONS["receivable" if is_receivable else "payable"]
    reversal_description = KONTANTMETOD_CUTOFF_DESCRIPTIONS["receivableReversal" if is_receivable else "payableReversal"]
    kind: KontantmetodCutoffKind = "receivable" if is_receivable else "payable"
    reversal_kind: KontantmetodCutoffKind = "receivable_reversal" if is_receivable else "payable_reversal"

    entry = await _create_entry(
      session,
      company_id,
      user_id,
      {
        "fiscal_period_id": fiscal_period_id,
        "entry_date": period_end,
        "description": description,
        "source_type": "year_end",
        "source_id": fiscal_period_id,
        "notes": build_cutoff_note(label, references),
        "lines": lines,
      },
    )

    try:
      await record_cutoff_marker(session, company_id, fiscal_period_id, kind, entry["id"])

      reversal = await _create_entry(
        session,
        company_id,
        user_id,
        {
          "fiscal_period_id": next_fiscal_period_id,
          "entry_date": reversal_date,
          "description": reversal_description,
          "source_type": "year_end",
          "source_id": fiscal_period_id,
          "notes": build_cutoff_note(f"Vändning {label.lower()}", references),
          "lines": reverse_lines(lines),
        },
      )

      try:
        await record_cutoff_marker(session, company_id, fiscal_period_id, reversal_kind, reversal["id"])
      except Exception:
        # The vändning committed but is not recorded as one, so the VAT functions would count it. Storno it here; the
        # outer handler then stornoes the cut-off, and both periods net back to zero.
        try:
          await _reverse_entry(session, company_id, user_id, reversal["id"], reversal_date)
        except Exception as storno_error:
          log.error(  # noqa: TRY400 - the TS log.error, without a traceback
            "unmarked cut-off vändning could not be stornoed: it will be counted in the next momsdeklaration until corrected by hand",
            error=str(storno_error),
            companyId=str(company_id),
            entryId=reversal["id"],
          )
        raise

      return entry, reversal
    except Exception as reversal_error:
      # Compensate: an un-reversed cut-off is worse than no cut-off at all. Storno in the same period as the cut-off so
      # the pair nets to zero inside the year being closed.
      storno_id: str | None = None
      try:
        storno = await _reverse_entry(session, company_id, user_id, entry["id"], period_end)
        storno_id = storno["id"]
      except Exception as storno_error:
        log.error(  # noqa: TRY400 - the TS log.error, without a traceback
          "cut-off reversal failed AND the compensating storno failed: 1510/2440 left inflated, manual correction required",
          error=str(storno_error),
          companyId=str(company_id),
          entryId=entry["id"],
        )
      key = "receivable" if is_receivable else "payable"
      posted_ids = {f"{key}_entry_id": entry["id"]}
      if storno_id:
        posted_ids[f"{key}_storno_entry_id"] = storno_id
      message = (
        f"Bokslutsavgränsningen för {label.lower()} kunde inte märkas och har återförts"
        if isinstance(reversal_error, KontantmetodCutoffMarkerError)
        else f"Vändningen för {label.lower()} kunde inte bokföras"
      )
      raise KontantmetodCutoffPartialError(message, posted_ids, reversal_error) from reversal_error

  if receivable_lines and result.receivable_entry is None:
    result.receivable_entry, result.receivable_reversal = await post_pair(receivable_lines, "Kundfordringar", [r.reference for r in receivables])

  if payable_lines and result.payable_entry is None:
    try:
      result.payable_entry, result.payable_reversal = await post_pair(payable_lines, "Leverantörsskulder", [p.reference for p in payables])
    except Exception as err:
      completed_ids: dict[str, str] = {}
      if result.receivable_entry is not None:
        completed_ids["receivable_entry_id"] = result.receivable_entry["id"]
      if result.receivable_reversal is not None:
        completed_ids["receivable_reversal_entry_id"] = result.receivable_reversal["id"]
      if not completed_ids:
        raise
      if isinstance(err, KontantmetodCutoffPartialError):
        raise KontantmetodCutoffPartialError(err.message, {**completed_ids, **err.posted_ids}, err.cause) from err
      raise KontantmetodCutoffPartialError("Leverantörsskuldernas bokslutsavgränsning kunde inte slutföras", completed_ids, err) from err

  return result


# The per-invoice carry of the f55bc8614 pin (#3440), needed by platform.tests.08's kontantmetod-cutoff-new-year-payment
# before the bookkeeping delta ports it (PLAN 4.10, RULINGS 1).

# src/lib/core/bookkeeping/kontantmetod-cutoff.ts KONTANTMETOD_CARRY_SUPPLIER_STATUSES (owner value stub, copied
# verbatim; pinned by tests/parity/platform/test_parity_owner_values_and_early_ports.py against
# kontantmetod_vat_owner_values.expected.json.gz): every supplier_invoices status in which the invoice can still be
# owed on period end; only 'reversed' is left out.
KONTANTMETOD_CARRY_SUPPLIER_STATUSES: tuple[str, ...] = ("registered", "approved", "overdue", "disputed", "partially_paid", "paid", "credited")


def build_kontantmetod_carry_lines(doc: dict[str, Any], entity_type: str) -> dict[str, Any]:
  """buildKontantmetodCarryLines: the lines of one invoice's carry verifikat, pure ({mode: 'full' | 'proportional',
  lines}). `doc` is the TS KontantmetodCarryDoc ({side: 'customer', invoice, reference, creditNote, outstandingOwn,
  customerShareOwn, deductionShare?} or {side: 'supplier', invoice, items, supplierType, chart?, reference, creditNote,
  outstandingOwn, totalOwn}). An invoice entirely open on period end carries its own registration verifikat
  (faktureringsmetoden's shape, ROT/RUT's 1513 leg included); a partly settled one the same lines scaled to the open
  part."""
  raise PortStub("src/lib/core/bookkeeping/kontantmetod-cutoff.ts:buildKontantmetodCarryLines")


def kontantmetod_carry_description(side: Literal["customer", "supplier"], reference: str, credit_note: bool, deduction_share: bool = False) -> str:
  """kontantmetodCarryDescription: the carry verifikat's description, e.g. 'Kundfaktura <ref>: obetald vid bokslut
  (kontantmetoden)'."""
  raise PortStub("src/lib/core/bookkeeping/kontantmetod-cutoff.ts:kontantmetodCarryDescription")


def build_paid_before_posting_correction_lines(args: dict[str, Any]) -> list[dict[str, Any]]:
  """buildPaidBeforePostingCorrectionLines: the rättelse lines of a cash verifikat E booked before the cut-off, from
  {side, reference, cashLines, carryLines, paymentAmount}: E's bank leg stays, its revenue or cost and moms become one
  line clearing 1510 / 2440 at the carried amount (customer: Dr 19xx / Cr 1510; supplier: Dr 2440 / Cr 19xx), a foreign
  invoice's difference on 3960 / 7960. Raises KontantmetodCorrectionError when E is not that shape."""
  raise PortStub("src/lib/core/bookkeeping/kontantmetod-cutoff.ts:buildPaidBeforePostingCorrectionLines")


async def record_kontantmetod_cutoff_link(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: UUID | str,
  journal_entry_id: UUID | str,
  invoice_id: UUID | str | None = None,
  supplier_invoice_id: UUID | str | None = None,
) -> dict[str, Any]:
  """The record_kontantmetod_cutoff_link RPC (python_service): mark a posted year_end verifikat as one invoice's carry
  and link the invoice to it. Returns the RPC's jsonb ({ok, code?, marker_id?, kind?, journal_entry_id?, details?})."""
  raise PortStub("function:record_kontantmetod_cutoff_link")
