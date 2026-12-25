"""Kontantmetoden year-end cut-off (BFL 5 kap 2 §): årsomföring per invoice (port of
lib/core/bookkeeping/kontantmetod-cutoff.ts at f55bc8614, whole).

Under kontantmetoden (bokslutsmetoden) affärshändelser are booked when cash moves, so open customer and supplier
invoices never reach 1510 / 2440 during the year. BFL still requires them booked at räkenskapsårets utgång, and the moms
on an invoice still open at the year end belongs to the final VAT period of that year.

One year_end verifikat per invoice open at period end, dated on period_end, built by the invoice's own registration line
builder (ordinary moms accounts, the full ROT/RUT 1513 leg, currency metadata on 1510 / 2440), and LINKED to the invoice
through invoices.journal_entry_id / supplier_invoices.registration_journal_entry_id. There is no vändning.

Why the link is the design (#3440): every payment door already routes on it, so the year-2 payment, credit note,
kundförlust, FX difference and ROT/RUT payout clear 1510 / 2440 with no door change and the moms is declared once, in the
closed year. An aggregate verifikat linked to many invoices breaks every reader that resolves an invoice's own booking.

The cut-off this replaced posted two aggregate verifikat with a day-one vändning the VAT functions excluded, while the
invoices stayed unlinked: the year-2 payment then declared the same moms again. Periods that hold such a legacy cut-off
keep their posted figures and are judged by the legacy inspector below.

What a cut-off IS lives in kontantmetod_cutoff_entries (kind receivable_invoice / payable_invoice with the invoice id),
written together with the link by record_kontantmetod_cutoff_link. The database guards a carry: no payment row dated on
or before it, no kontantmetod cash verifikat for a carried invoice, and a storno only on its own date while nothing has
settled the invoice (the storno releases the link, so a re-run carries the invoice again).

An invoice paid after period end, before the cut-off was posted, already has a kontantmetod cash verifikat that booked
revenue or cost and moms in the new year. After its carry posts, that verifikat is corrected with correct_entry (BFL 5
kap 5 §) on its own date: the rättelse keeps the bank leg and clears 1510 / 2440 instead. What the rule cannot correct is
listed for the user, never guessed.

Money is the TS's doubles; the line math runs in whole öre so a verifikat balances. The carry documents, their rows and
the journal lines are the TS's objects (dicts, a document's own keys in camelCase).
"""

import hashlib
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, Literal, NoReturn
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import customer_invoice_underlag, engine, posting_port, supplier_invoice_underlag
from api.bookkeeping.chart_vat_treatments import chart_vat_treatments_loader
from api.bookkeeping.credit_note_state import is_credit_note_document, is_settled_credit_note
from api.bookkeeping.invoice_lines import (
  InvoiceFxRateMissingError,
  build_credit_note_lines,
  build_deduction_carry_lines,
  build_invoice_registration_lines,
  header_to_sek_or_throw,
)
from api.bookkeeping.kontantmetod_cutoff_texts import legacy_kontantmetod_vandning_warning as legacy_kontantmetod_vandning_warning
from api.bookkeeping.ledger_business_events import correction_business_events
from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.posting_types import EventSource
from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.bookkeeping.service import get_revenue_account
from api.bookkeeping.supplier_invoice_description import build_supplier_description
from api.bookkeeping.supplier_invoice_registration_lines import is_supplier_invoice_reverse_charge, supplier_invoice_registration_lines, to_sek_or_throw
from api.bookkeeping.vat_entries import (
  generate_reverse_charge_purchase_lines,
  resolve_reverse_charge_rate,
  reverse_charge_on_account,
  supplier_invoice_reverse_charge_kind,
)
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.bookkeeping.written_off_as_of import invoices_written_off_as_of
from api.bookkeeping.year_end_business_events import kontantmetod_cutoff_business_event, system_derived_link_basis, year_end_storno_business_event
from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.invariants.account_number import is_account_number
from api.common.js_json import js_number, js_stringify, js_to_number, utf16_sort_key
from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.currency.currency_utils import is_ledger_currency, sek_of_foreign
from api.invoices import service as invoicing
from api.invoices.matchable_statuses import OWED_INVOICE_STATUSES
from api.money import js_math_round, round_ore_double
from api.reports import service as reports
from api.reports.reskontra_payments import PaymentsAsOf

log = structlog.get_logger("kontantmetod-cutoff")

ORE_TOLERANCE = 0.005

# ── kontantmetod-cutoff.ts ─────────────────────────────────────────────────────────────────────────────────────────

# Vilande utgående moms per VAT treatment; rates outside 25/12/6 carry no Swedish output moms.
VILANDE_OUTPUT_VAT_ACCOUNTS: dict[str, str] = {"standard_25": "2618", "reduced_12": "2628", "reduced_6": "2638"}
# Vilande ingående moms: one account for every rate.
VILANDE_INPUT_VAT_ACCOUNT = "2648"
RECEIVABLES_ACCOUNT = "1510"
# BAS 1513, Kundfordringar delad faktura: Skatteverket's ROT/RUT share.
_ROT_RUT_RECEIVABLE_ACCOUNT = "1513"
PAYABLES_ACCOUNT = "2440"

# Grundbok text for the four LEGACY cut-off verifikat. DISPLAY ONLY: what a cut-off verifikat IS lives in
# kontantmetod_cutoff_entries.kind. A carry's text (kontantmetod_carry_description) must never equal any of these: the
# race guard index keys on them.
KONTANTMETOD_CUTOFF_DESCRIPTIONS = {
  "receivable": "Kundfordringar vid bokslut (kontantmetoden)",
  "receivableReversal": "Vändning kundfordringar bokslut (kontantmetoden)",
  "payable": "Leverantörsskulder vid bokslut (kontantmetoden)",
  "payableReversal": "Vändning leverantörsskulder bokslut (kontantmetoden)",
}

type LegacyKontantmetodCutoffKind = Literal["receivable", "receivable_reversal", "payable", "payable_reversal"]
# Every marker kind: the four legacy ones, and the per-invoice carry of a customer or supplier invoice.
type KontantmetodCutoffKind = LegacyKontantmetodCutoffKind | Literal["receivable_invoice", "payable_invoice"]
type CarrySide = Literal["customer", "supplier"]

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
  # [{rate, base, nonBasisBase, kind}]: the complete output/input pair and its basis box, never split into 2648.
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


# One invoice open at period end and not linked to any verifikat: the source of one carry verifikat (the TS
# KontantmetodCarryDoc). Amounts are in the invoice's own currency and signed like its total.
#
# {side: 'customer', invoice (with items), reference, creditNote, outstandingOwn, customerShareOwn, deductionShare?}:
# deductionShare carries Skatteverket's share alone, of a ROT/RUT invoice the customer paid in the year under
# kontantmetodens two steps, whose payout was still to come on period end (_find_deduction_share_carries).
# {side: 'supplier', invoice, items, supplierType, chart?, reference, creditNote, outstandingOwn, totalOwn}: chart is
# the company's momskoder, set only for a reverse-charge invoice.
type KontantmetodCarryDoc = dict[str, Any]


@dataclass
class PaidBeforePosting:
  """An invoice open at period end that was paid after it, before the cut-off was posted, through a generated
  kontantmetod cash verifikat (entry_id), which correct_entry corrects after the carry posts. The resume case, an invoice
  already carried whose correction is still missing, is listed the same way with its carry."""

  side: CarrySide
  invoice_id: str
  reference: str
  # The cash verifikat booked at payment.
  entry_id: str
  entry_date: str
  # The one payment row that points at it, and its amount in the invoice's own currency.
  payment_row_id: str
  payment_amount: float
  # The carry verifikat when the invoice is already carried, else None.
  carry_entry_id: str | None


@dataclass
class PaidBeforePostingManual:
  """The same situation where the verifikat cannot be corrected automatically: it settles several invoices, is not a
  generated cash verifikat, or the payment row has none (KONTANTMETOD_CUTOFF_PAID_BEFORE_POSTING_MANUAL)."""

  side: CarrySide
  invoice_id: str
  reference: str
  entry_id: str | None
  entry_date: str | None
  payment_row_id: str
  reason: Literal["shared_verifikat", "not_generated_cash_entry", "no_verifikat"]


@dataclass
class LegacyCoveredInvoice:
  """An invoice a legacy cut-off (with vändning) already covered at an earlier year end and that is still open. Its moms
  may already have been declared through it, so it is withheld from the automatic carry (KONTANTMETOD_LEGACY_COVERED)
  until the byrå acknowledges it by id."""

  side: CarrySide
  invoice_id: str
  reference: str
  # period_end of the earliest legacy cut-off that covered it.
  legacy_period_end: str


@dataclass
class LegacyCutoffRef:
  """An earlier year end closed with a legacy cut-off (aggregate + vändning)."""

  fiscal_period_id: str
  period_end: str
  receivable: bool
  payable: bool


@dataclass
class RotPartialManualInvoice:
  """A ROT/RUT invoice the rule cannot carry, with what a manual carry of it must hold: SEK magnitudes at the invoice's
  own rate, the rate the year-2 clearing credits."""

  invoice_id: str
  reference: str
  credit_note: bool
  # The customer share still open on period end: exactly what goes on 151x (1513 excluded). None when it cannot be
  # translated to SEK; such an invoice cannot be carried manually either.
  open_customer_share_sek: float | None
  # Exactly what goes on 1513: Skatteverket's share of the open part. The share of the part paid before period end was
  # booked at that payment and is never carried again.
  open_deduction_sek: float
  # The year-2 payment and payout clear 1510 / 1513 with no moms, so when the open part carries moms the carry books it.
  open_part_has_vat: bool


@dataclass
class CutoffCollection:
  # Legacy aggregate rows: what a legacy cut-off of THIS period would book, read only in legacy mode.
  receivables: list[CutoffReceivable]
  payables: list[CutoffPayable]
  # Invoices whose vat_treatment is missing (never guessed at).
  unknown_vat_treatment: list[str]
  # Invoices carrying moms on a treatment that cannot have Swedish output moms.
  stray_vat_on_zero_rate: list[str]
  # Settled with neither a payment row nor paid_at: their period-end state is an assumption, always disclosed.
  undated_settlements: list[str]
  # Supplier invoices still owed that hold no rows (a provider migration's header, crm#1712): no cost account or moms is
  # guessed, so none is carried until the rows are added or the invoice is linked. Per invoice only.
  rowless_supplier_invoices: list[str] = field(default_factory=list)
  # Per-invoice årsomföring: every unlinked invoice to carry, one verifikat each.
  carries: list[KontantmetodCarryDoc] = field(default_factory=list)
  # ROT/RUT (and grön teknik) invoices with any settlement before period end, or a reclaimed deduction: never carried
  # automatically (KONTANTMETOD_CUTOFF_ROT_PARTIAL_MANUAL). By reference, and by id with the bounds of a manual carry.
  rot_partial_manual: list[str] = field(default_factory=list)
  rot_partial_manual_invoices: list[RotPartialManualInvoice] = field(default_factory=list)
  paid_before_posting: list[PaidBeforePosting] = field(default_factory=list)
  paid_before_posting_manual: list[PaidBeforePostingManual] = field(default_factory=list)
  # Withheld from `carries` until acknowledged.
  legacy_covered: list[LegacyCoveredInvoice] = field(default_factory=list)


@dataclass
class KontantmetodCarryPlan:
  """One carry verifikat, ready to post: what the preview shows is what posts."""

  side: CarrySide
  invoice_id: str
  reference: str
  credit_note: bool
  # 'full': the registration builder's lines exactly. 'proportional': the invoice was partly settled on period end, so
  # the same lines are scaled to the part still open. 'manual': lines the accountant wrote for an invoice the rule
  # cannot carry, checked by build_kontantmetod_manual_carry_plan and posted and linked like any carry.
  mode: Literal["full", "proportional", "manual"]
  description: str
  notes: str
  lines: list[dict[str, Any]]
  # The 1510 / 2440 leg in SEK, a magnitude.
  total: float


@dataclass
class KontantmetodCutoffAssessment:
  # 'legacy' when this period already holds a posted legacy cut-off: it is judged by the legacy inspector and nothing
  # new is posted into it.
  mode: Literal["per_invoice", "legacy"]
  collection: CutoffCollection
  # per_invoice: one plan per invoice still to carry. Empty in legacy mode.
  plans: list[KontantmetodCarryPlan]
  # Legacy mode only: the aggregate lines the legacy inspector compares.
  lines: CutoffLines
  # Legacy mode: the inspector's status. per_invoice: a summary of `complete`.
  postings: KontantmetodCutoffPostingStatus
  # Nothing is left to do for the cut-off of this period.
  complete: bool
  # Earlier year ends closed with a legacy cut-off, for the warning.
  legacy_cutoffs: list[LegacyCutoffRef]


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
      key = f"{group['kind']}:{js_number(group['rate'])}"
      current = reverse_charge_by_group.get(key) or {"rate": group["rate"], "baseOre": 0, "nonBasisBaseOre": 0, "kind": group["kind"]}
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
        kind=group["kind"],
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
  """LEGACY: find a complete aggregate cut-off and its day-one reversals through their kontantmetod_cutoff_entries marker rows (never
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

  def match_one(kind: LegacyKontantmetodCutoffKind, period_id: str, lines: list[dict[str, Any]], expected_date: str) -> str | None:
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


def rowless_supplier_invoices_message(references: Sequence[str]) -> str:
  """Why `rowless_supplier_invoices` cannot be carried and what clears them, one wording for the readiness blocker and
  the cut-off tool's refusal."""
  count = len(references)
  shown = ", ".join(references[:10])
  rest = f" och {count - 10} till" if count > 10 else ""
  subject = (
    "1 leverantörsfaktura som var obetald vid periodens slut saknar"
    if count == 1
    else f"{count} leverantörsfakturor som var obetalda vid periodens slut saknar"
  )
  return (
    f"{subject} fakturarader, så årsomföringen kan inte avgöra kostnadskonto och moms: {shown}{rest}. "
    + "Lägg till raderna på fakturan, eller koppla den till den befintliga verifikation som redan bokförde den, "
    + "och kör avgränsningen igen."
  )


def _empty_cutoff_lines() -> CutoffLines:
  return CutoffLines(receivable_lines=[], payable_lines=[], receivable_total=0, payable_total=0)


def sorted_cutoff_collection(collection: CutoffCollection) -> CutoffCollection:
  return CutoffCollection(
    receivables=sorted(collection.receivables, key=lambda r: r.id),
    payables=sorted(
      (replace(row, net_by_account=sorted(row.net_by_account, key=lambda b: b["account"])) for row in collection.payables),
      key=lambda r: r.id,
    ),
    unknown_vat_treatment=sorted(collection.unknown_vat_treatment, key=utf16_sort_key),
    stray_vat_on_zero_rate=sorted(collection.stray_vat_on_zero_rate, key=utf16_sort_key),
    undated_settlements=sorted(collection.undated_settlements, key=utf16_sort_key),
    rowless_supplier_invoices=sorted(collection.rowless_supplier_invoices, key=utf16_sort_key),
    carries=sorted(collection.carries, key=lambda doc: (doc["side"], doc["invoice"]["id"])),
    rot_partial_manual=sorted(collection.rot_partial_manual, key=utf16_sort_key),
    rot_partial_manual_invoices=sorted(collection.rot_partial_manual_invoices, key=lambda r: r.invoice_id),
    paid_before_posting=sorted(collection.paid_before_posting, key=lambda r: (r.side, r.invoice_id)),
    paid_before_posting_manual=sorted(collection.paid_before_posting_manual, key=lambda r: (r.side, r.invoice_id)),
    legacy_covered=sorted(collection.legacy_covered, key=lambda r: (r.side, r.invoice_id)),
  )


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
  # The TS object as collectKontantmetodCutoff builds it, in its key order; so are the shapes below.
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
    out["reverseChargeGroups"] = [{key: group[key] for key in ("rate", "base", "nonBasisBase", "kind")} for group in row.reverse_charge_groups]
  out["netByAccount"] = [{"account": b["account"], "amount": b["amount"]} for b in row.net_by_account]
  return out


def _paid_json(row: PaidBeforePosting | PaidBeforePostingManual) -> dict[str, Any]:
  out: dict[str, Any] = {
    "side": row.side,
    "invoiceId": row.invoice_id,
    "reference": row.reference,
    "paymentRowId": row.payment_row_id,
    "entryId": row.entry_id,
    "entryDate": row.entry_date,
  }
  if isinstance(row, PaidBeforePostingManual):
    return {**out, "reason": row.reason}
  return {**out, "paymentAmount": row.payment_amount, "carryEntryId": row.carry_entry_id}


def _canonical_collection(collection: CutoffCollection) -> dict[str, Any]:
  """The part of a collection that decides what gets posted, in a stable order: the carries by identity and amount
  rather than as whole invoice rows, whose bookkeeping-irrelevant columns would make the comparison churn."""
  rows = sorted_cutoff_collection(collection)
  return {
    "receivables": [_receivable_json(r) for r in rows.receivables],
    "payables": [_payable_json(p) for p in rows.payables],
    "unknownVatTreatment": rows.unknown_vat_treatment,
    "strayVatOnZeroRate": rows.stray_vat_on_zero_rate,
    "undatedSettlements": rows.undated_settlements,
    "rowlessSupplierInvoices": rows.rowless_supplier_invoices,
    "carries": [{"side": doc["side"], "id": doc["invoice"]["id"], "outstanding_own": round_ore_double(float(doc["outstandingOwn"]))} for doc in rows.carries],
    "rotPartialManual": rows.rot_partial_manual,
    "rotPartialManualInvoices": [
      {
        "invoiceId": r.invoice_id,
        "reference": r.reference,
        "creditNote": r.credit_note,
        "openCustomerShareSek": r.open_customer_share_sek,
        "openDeductionSek": r.open_deduction_sek,
        "openPartHasVat": r.open_part_has_vat,
      }
      for r in rows.rot_partial_manual_invoices
    ],
    "paidBeforePosting": [_paid_json(r) for r in rows.paid_before_posting],
    "paidBeforePostingManual": [_paid_json(r) for r in rows.paid_before_posting_manual],
    "legacyCovered": [
      {"side": r.side, "invoiceId": r.invoice_id, "reference": r.reference, "legacyPeriodEnd": r.legacy_period_end} for r in rows.legacy_covered
    ],
  }


def cutoff_preview_fingerprint(
  *,
  collection: CutoffCollection,
  lines: CutoffLines,
  entity_type: str,
  period_end: str,
  plans: Sequence[KontantmetodCarryPlan] | None = None,
  corrections: "Sequence[PaidBeforePostingCorrectionPreview] | None" = None,
  correction_refusals: "Sequence[PaidBeforePostingCorrectionRefusal] | None" = None,
  acknowledged_filed_vat_periods: Sequence[str] | None = None,
  acknowledged_legacy_invoice_ids: Sequence[str] | None = None,
) -> str:
  """The fingerprint (sha256, hex) a staged cut-off is approved against: the collection, every carry verifikat, every
  correction of a cash verifikat booked before the cut-off (or why it cannot be corrected), the legacy aggregate lines,
  the entity type, the period end and what the approver acknowledged. Any change to what would be posted, or to what was
  acknowledged, changes it."""
  payload = js_stringify(
    {
      "collection": _canonical_collection(collection),
      "entity_type": entity_type,
      "period_end": period_end,
      "reversal_date": next_day(period_end),
      "receivable_lines": _canonical_lines(lines.receivable_lines),
      "payable_lines": _canonical_lines(lines.payable_lines),
      "plans": [
        {"side": plan.side, "invoice_id": plan.invoice_id, "mode": plan.mode, "description": plan.description, "lines": _canonical_lines(plan.lines)}
        for plan in sorted(plans or [], key=lambda p: (p.side, p.invoice_id))
      ],
      "corrections": [
        {
          "side": c.side,
          "invoice_id": c.invoice_id,
          "entry_id": c.entry_id,
          "entry_date": c.entry_date,
          "corrected_lines": _canonical_lines(c.corrected_lines),
        }
        for c in sorted(corrections or [], key=lambda c: (c.side, c.invoice_id, c.entry_id))
      ],
      "correction_refusals": [
        {"side": r.side, "invoice_id": r.invoice_id, "entry_id": r.entry_id, "reason": r.reason}
        for r in sorted(correction_refusals or [], key=lambda r: (r.side, r.invoice_id, r.entry_id))
      ],
      "acknowledged_filed_vat_periods": sorted(set(acknowledged_filed_vat_periods or []), key=utf16_sort_key),
      "acknowledged_legacy_invoice_ids": sorted(set(acknowledged_legacy_invoice_ids or []), key=utf16_sort_key),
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
    return float(sek_of_foreign(amount, rate))
  raise ValueError(f"Faktura {row.get('id') or ''} i {currency} saknar användbart SEK-belopp eller valutakurs")


# ── Per-invoice carry lines (årsomföring) ──────────────────────────────────────────────────────────────────────────

# The receivable / payable account the carry leaves the invoice on.
_CARRY_ANCHOR_ACCOUNT: dict[str, str] = {"customer": RECEIVABLES_ACCOUNT, "supplier": PAYABLES_ACCOUNT}


def _sign(value: float) -> int:
  """Math.sign."""
  return (value > 0) - (value < 0)


def _net_ore(line: Mapping[str, Any]) -> int:
  """The line's debit less its credit, in whole öre."""
  return _to_ore(_js_num(line.get("debit_amount"))) - _to_ore(_js_num(line.get("credit_amount")))


def _mirror_lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """Swap every debit and credit, keeping everything else (a credit note's mirror, a storno's lines)."""
  return [
    {
      **line,
      "debit_amount": line["credit_amount"],
      "credit_amount": line["debit_amount"],
      **({"amount_in_currency": -line["amount_in_currency"]} if line.get("amount_in_currency") is not None else {}),
    }
    for line in lines
  ]


def _anchor_index(lines: Sequence[Mapping[str, Any]], account: str) -> int:
  anchors = [index for index, line in enumerate(lines) if line["account_number"] == account]
  if len(anchors) != 1:
    raise ValueError(f"Årsomföringen ska ha exakt en rad på {account}, hittade {len(anchors)}")
  return anchors[0]


def _scale_carry_lines(full: list[dict[str, Any]], anchor_account: str, target_sek: float, target_own: float) -> list[dict[str, Any]]:
  """Scale a full registration verifikat to the part of the invoice still open: the anchor (1510 / 2440) becomes exactly
  `target_sek`, every other line its proportional share in whole öre, and the rounding residual lands on the largest line
  so the verifikat balances. The accounts are the registration builder's own."""
  anchor_at = _anchor_index(full, anchor_account)
  anchor_net_ore = _net_ore(full[anchor_at])
  if anchor_net_ore == 0:
    raise ValueError(f"Årsomföringens rad på {anchor_account} saknar belopp")
  target_ore = _to_ore(target_sek) * _sign(anchor_net_ore)
  ratio = target_ore / anchor_net_ore

  scaled = {index: int(js_math_round(_net_ore(line) * ratio)) for index, line in enumerate(full) if index != anchor_at}
  # The other lines must net to the anchor's opposite, to the öre.
  residual = -target_ore - sum(scaled.values())
  if residual != 0 and scaled:
    scaled[max(scaled, key=lambda index: abs(scaled[index]))] += residual

  def sides(ore: int) -> dict[str, Any]:
    return {"debit_amount": _to_kronor(ore) if ore > 0 else 0, "credit_amount": _to_kronor(-ore) if ore < 0 else 0}

  result: list[dict[str, Any]] = []
  for index, line in enumerate(full):
    if index == anchor_at:
      own = line.get("amount_in_currency")
      foreign = {} if own is None else {"amount_in_currency": _sign(own) * round_ore_double(abs(target_own))}
      result.append({**line, **sides(target_ore), **foreign})
    elif scaled[index] != 0:
      result.append({**line, **sides(scaled[index])})
  return result


def _supplier_carry_description(invoice: Mapping[str, Any]) -> str:
  """Line text of a supplier carry: the registration verifikat's own line text, without the supplier name."""
  return build_supplier_description("Leverantörsfaktura", invoice.get("supplier_invoice_number"), None, f"(ankomstnr {invoice.get('arrival_number')})")


def _full_supplier_carry_lines(doc: KontantmetodCarryDoc) -> list[dict[str, Any]]:
  invoice = doc["invoice"]
  desc, supplier_type, chart = _supplier_carry_description(invoice), doc["supplierType"], doc.get("chart")
  if not doc["creditNote"]:
    return supplier_invoice_registration_lines(invoice, doc["items"], supplier_type, desc, chart, defer_accruals=False)
  # A leverantörskreditfaktura keeps the original's items, each signed as the original books it (crm#1094: a rabatt row
  # stays negative): the registration shape of the credited amount, mirrored, is the credit note's verifikat. Rows
  # stored with the credit note's own (negative) sign are turned as a whole, never row by row.
  net = 0.0
  for item in doc["items"]:
    net += _js_num(item.get("line_total"))
  sign = -1 if net < 0 else 1
  items = [{**item, "line_total": sign * _js_num(item.get("line_total")), "vat_amount": sign * _js_num(item.get("vat_amount"))} for item in doc["items"]]
  header = {**invoice, "total": abs(_js_num(invoice["total"]))}
  return _mirror_lines(supplier_invoice_registration_lines(header, items, supplier_type, desc, chart, defer_accruals=False))


def build_kontantmetod_carry_lines(doc: KontantmetodCarryDoc, entity_type: str) -> dict[str, Any]:
  """buildKontantmetodCarryLines: the lines of one invoice's carry verifikat, pure: {lines, mode ('full' |
  'proportional'), anchorSek (the 1510 / 2440 leg, a magnitude)}.

  When the invoice was entirely open on period end the carry is its own registration verifikat exactly as
  faktureringsmetoden books it at issue, with accruals not deferred (no schedule exists under kontantmetoden, so a 29xx /
  17xx balance would never dissolve). For ROT/RUT that includes the 1513 leg.

  When part of it was settled on period end the same lines are scaled to the open part. The 1510 / 2440 leg is then the
  open part translated at the invoice rate, exactly what the year-2 clearing credits, so the receivable clears to the
  öre. A ROT/RUT invoice never gets here: the collector refuses it (KONTANTMETOD_CUTOFF_ROT_PARTIAL_MANUAL)."""
  invoice = doc["invoice"]
  customer = doc["side"] == "customer"

  if customer and doc.get("deductionShare"):
    # Skatteverket's share alone: the customer's share was booked at its payment in the year. Whole or not at all.
    share_lines = build_deduction_carry_lines(invoice, entity_type)
    if not share_lines:
      raise ValueError("Skatteverkets andel kan inte delas av fakturans rader")
    anchor_ore = sum(_net_ore(line) for line in share_lines if line["account_number"] == _ROT_RUT_RECEIVABLE_ACCOUNT)
    return {"lines": share_lines, "mode": "full", "anchorSek": _to_kronor(anchor_ore)}

  if customer:
    build = build_credit_note_lines if doc["creditNote"] else build_invoice_registration_lines
    full = build(invoice, entity_type, None, {"deferAccruals": False})
    full_own = float(doc["customerShareOwn"])
  else:
    full = _full_supplier_carry_lines(doc)
    full_own = float(doc["totalOwn"])
  open_own = float(doc["outstandingOwn"])
  anchor_account = _CARRY_ANCHOR_ACCOUNT[doc["side"]]

  if abs(open_own - full_own) < ORE_TOLERANCE:
    anchor = full[_anchor_index(full, anchor_account)]
    return {"lines": full, "mode": "full", "anchorSek": round_ore_double(float(anchor["debit_amount"]) + float(anchor["credit_amount"]))}

  currency, rate = invoice.get("currency"), invoice.get("exchange_rate")
  open_sek = header_to_sek_or_throw(abs(open_own), None, currency, rate) if customer else to_sek_or_throw(abs(open_own), currency, rate)
  target_sek = round_ore_double(abs(float(open_sek)))
  return {"lines": _scale_carry_lines(full, anchor_account, target_sek, open_own), "mode": "proportional", "anchorSek": target_sek}


def kontantmetod_carry_description(side: CarrySide, reference: str, credit_note: bool, deduction_share: bool = False) -> str:
  """kontantmetodCarryDescription: grundbok text of a carry verifikat. Display only: identity is the marker."""
  if side == "customer" and deduction_share:
    return f"Kundfaktura {reference}: Skatteverkets andel ej utbetald vid bokslut (kontantmetoden)"
  if side == "customer":
    return (
      f"Kreditfaktura {reference}: oreglerad vid bokslut (kontantmetoden)" if credit_note else f"Kundfaktura {reference}: obetald vid bokslut (kontantmetoden)"
    )
  return (
    f"Leverantörskreditfaktura {reference}: oreglerad vid bokslut (kontantmetoden)"
    if credit_note
    else f"Leverantörsfaktura {reference}: obetald vid bokslut (kontantmetoden)"
  )


def build_kontantmetod_carry_plan(doc: KontantmetodCarryDoc, entity_type: str) -> KontantmetodCarryPlan:
  """buildKontantmetodCarryPlan: the ready-to-post plan of one carry. Raises, naming the invoice, when the lines cannot
  be built (a foreign invoice with no usable rate) or do not balance: a cut-off is never posted on a guess."""
  reference = doc["reference"]
  try:
    built = build_kontantmetod_carry_lines(doc, entity_type)
  except PortStub:
    raise
  except Exception as e:
    raise ValueError(f"Årsomföringen för faktura {reference} kunde inte byggas: {_error_message(e)}") from e
  lines = built["lines"]
  finite = all(math.isfinite(line["debit_amount"]) and math.isfinite(line["credit_amount"]) for line in lines)
  if not finite or not line_balance(lines).balanced or built["anchorSek"] <= 0:
    raise ValueError(f"Årsomföringen för faktura {reference} balanserar inte")
  deduction_share = doc["side"] == "customer" and bool(doc.get("deductionShare"))
  return KontantmetodCarryPlan(
    side=doc["side"],
    invoice_id=doc["invoice"]["id"],
    reference=reference,
    credit_note=doc["creditNote"],
    mode=built["mode"],
    description=kontantmetod_carry_description(doc["side"], reference, doc["creditNote"], deduction_share),
    notes=f"Årsomföring kontantmetoden, BFL 5 kap 2 §, faktura {reference}",
    lines=lines,
    total=built["anchorSek"],
  )


# ── Manual carries (KONTANTMETOD_CUTOFF_ROT_PARTIAL_MANUAL) ─────────────────────────────────────────────────────────

KONTANTMETOD_MANUAL_CARRY_INVALID = "KONTANTMETOD_MANUAL_CARRY_INVALID"
# The manual carry's 1513 is not exactly Skatteverket's share of the open part.
KONTANTMETOD_MANUAL_CARRY_DEDUCTION_MISMATCH = "KONTANTMETOD_MANUAL_CARRY_DEDUCTION_MISMATCH"

_MANUAL_CARRY_MAX_LINES = 50
_OUTPUT_VAT = re.compile(r"26[123]")


class KontantmetodManualCarryError(Exception):
  """A manual carry the cut-off refuses to stage or post, naming why."""

  name = "KontantmetodManualCarryError"

  def __init__(self, message: str, code: str = KONTANTMETOD_MANUAL_CARRY_INVALID) -> None:
    super().__init__(message)
    self.message = message
    self.code = code


def _raw_number(value: Any) -> float:
  """`Number(value ?? 0)` of an unchecked JSON value; an object or a list reads as no number."""
  if isinstance(value, str):
    return js_to_number(value)
  return math.nan if isinstance(value, dict | list) else _js_num(value)


def _manual_carry_lines(raw_lines: list[Any], fail: Callable[[str], NoReturn]) -> list[dict[str, Any]]:
  lines: list[dict[str, Any]] = []
  for raw in raw_lines:
    line = raw if isinstance(raw, dict) else {}
    account = line.get("account_number")
    if not isinstance(account, str) or not is_account_number(account):
      fail("varje rad behöver ett fyrsiffrigt kontonummer")
    debit, credit = _raw_number(line.get("debit_amount")), _raw_number(line.get("credit_amount"))
    if not math.isfinite(debit) or not math.isfinite(credit) or debit < 0 or credit < 0:
      fail(f"raden på {account} har ett ogiltigt belopp")
    if (debit > 0) == (credit > 0):
      fail(f"raden på {account} ska ha antingen debet eller kredit")
    if round_ore_double(debit) != debit or round_ore_double(credit) != credit:
      fail(f"raden på {account} har belopp under öre")
    if account.startswith("19"):
      fail("en årsomföring bokför inga pengar: inga rader på 19xx")
    out: dict[str, Any] = {"account_number": account, "debit_amount": debit, "credit_amount": credit}
    description = line.get("line_description")
    if isinstance(description, str) and js_trim(description):
      out["line_description"] = js_trim(description)
    lines.append(out)
  return lines


def build_kontantmetod_manual_carry_plan(target: RotPartialManualInvoice, raw_lines: Any) -> KontantmetodCarryPlan:
  """buildKontantmetodManualCarryPlan: check the lines an accountant wrote for one ROT/RUT invoice the rule cannot
  carry, and turn them into a plan that posts and links exactly like a rule-built carry. Pure.

  The lines must balance, book no money (19xx), put exactly the open customer share on 151x outside 1513 (debit; credit
  for a credit note), and put on 1513 exactly Skatteverket's share of the open part
  (KONTANTMETOD_MANUAL_CARRY_DEDUCTION_MISMATCH otherwise). Every other line is the revenue (3xxx) and output moms (261x
  to 263x) behind those two receivables, on the opposite side: revenue always, moms whenever the open part carries moms
  and never when it does not. How the revenue and the moms split is the accountant's: the moms already booked at the
  year-1 payment cannot be read back by a rule."""

  def fail(why: str) -> NoReturn:
    raise KontantmetodManualCarryError(f"Manuell årsomföring av faktura {target.reference}: {why}")

  open_share = target.open_customer_share_sek
  if open_share is None or open_share <= 0:
    fail("den obetalda delen kan inte räknas om till kronor")
  if not isinstance(raw_lines, list) or not 2 <= len(raw_lines) <= _MANUAL_CARRY_MAX_LINES:
    fail(f"ange mellan 2 och {_MANUAL_CARRY_MAX_LINES} rader")
  lines = _manual_carry_lines(raw_lines, fail)
  if not line_balance(lines).balanced:
    fail("raderna balanserar inte")

  # The invoice's own side: a kundfordran is a debit, a credit note's a credit.
  sign = -1 if target.credit_note else 1

  def net(accept: Callable[[str], bool]) -> int:
    return sum(_net_ore(line) for line in lines if accept(line["account_number"])) * sign

  open_ore = _to_ore(open_share)
  receivable_ore = net(lambda account: account.startswith("151") and account != _ROT_RUT_RECEIVABLE_ACCOUNT)
  if receivable_ore != open_ore:
    fail(
      f"kundfordran (151x utom 1513) ska vara {js_number(_to_kronor(open_ore))} kr på fakturans sida, "
      + f"raderna bokför {js_number(_to_kronor(receivable_ore))} kr"
    )
  deduction_ore = net(lambda account: account == _ROT_RUT_RECEIVABLE_ACCOUNT)
  open_deduction_ore = _to_ore(target.open_deduction_sek)
  if deduction_ore != open_deduction_ore:
    raise KontantmetodManualCarryError(
      f"Manuell årsomföring av faktura {target.reference}: 1513 ska vara exakt Skatteverkets andel av den "
      + f"obetalda delen, {js_number(_to_kronor(open_deduction_ore))} kr på fakturans sida, raderna bokför "
      + f"{js_number(_to_kronor(deduction_ore))} kr (andelen för den betalda delen bokfördes vid betalningen)",
      KONTANTMETOD_MANUAL_CARRY_DEDUCTION_MISMATCH,
    )

  # Everything else is the revenue and moms behind those receivables: with the lines balanced and nothing else allowed,
  # together they equal the open customer share plus the 1513 share exactly.
  def is_revenue(account: str) -> bool:
    return account.startswith("3")

  def is_output_vat(account: str) -> bool:
    return _OUTPUT_VAT.match(account) is not None

  for line in lines:
    account = line["account_number"]
    if not account.startswith("151") and not is_revenue(account) and not is_output_vat(account):
      fail(f"konto {account} hör inte till en årsomföring: utöver 151x och 1513 bokförs bara " + "intäkt (3xxx) och utgående moms (261x till 263x)")
  revenue_ore, vat_ore = -net(is_revenue), -net(is_output_vat)
  if revenue_ore <= 0:
    fail("intäkten för den obetalda delen saknas (3xxx på motsatt sida mot kundfordran)")
  if target.open_part_has_vat and vat_ore <= 0:
    fail("momsen för den obetalda delen saknas (utgående moms 261x till 263x på motsatt sida mot kundfordran)")
  if not target.open_part_has_vat and vat_ore != 0:
    fail("fakturan har ingen moms att bokföra på 26xx")

  return KontantmetodCarryPlan(
    side="customer",
    invoice_id=target.invoice_id,
    reference=target.reference,
    credit_note=target.credit_note,
    mode="manual",
    description=kontantmetod_carry_description("customer", target.reference, target.credit_note),
    notes=f"Manuell årsomföring kontantmetoden, BFL 5 kap 2 §, faktura {target.reference}",
    lines=lines,
    total=_to_kronor(open_ore),
  )


def resolve_kontantmetod_manual_carries(collection: CutoffCollection, raw: Any) -> list[KontantmetodCarryPlan]:
  """resolveKontantmetodManualCarries: the manual carries of one cut-off ([{invoice_id, lines}]), checked against the
  invoices waiting for one. Raises KontantmetodManualCarryError for a malformed input, an invoice that is not waiting,
  an invoice named twice, or lines that fail build_kontantmetod_manual_carry_plan. Pure."""
  if raw is None:
    return []
  if not isinstance(raw, list):
    raise KontantmetodManualCarryError("manual_carries ska vara en lista med { invoice_id, lines }")
  eligible = {item.invoice_id: item for item in collection.rot_partial_manual_invoices}
  plans: dict[str, KontantmetodCarryPlan] = {}
  for item in raw:
    invoice_id = item.get("invoice_id") if isinstance(item, dict) else None
    if not isinstance(invoice_id, str) or not invoice_id:
      raise KontantmetodManualCarryError("varje manuell årsomföring behöver invoice_id")
    if invoice_id in plans:
      raise KontantmetodManualCarryError(f"faktura {invoice_id} förekommer två gånger i manual_carries")
    target = eligible.get(invoice_id)
    if target is None:
      raise KontantmetodManualCarryError(
        f"faktura {invoice_id} väntar inte på en manuell årsomföring (bara fakturor under KONTANTMETOD_CUTOFF_ROT_PARTIAL_MANUAL)"
      )
    plans[invoice_id] = build_kontantmetod_manual_carry_plan(target, item.get("lines"))
  return [plans[invoice_id] for invoice_id in sorted(plans)]


def manual_carry_input_of(plan: KontantmetodCarryPlan) -> dict[str, Any]:
  """manualCarryInputOf: the plain input form of a manual carry plan ({invoice_id, lines}), what is staged and
  re-checked at approval."""
  return {
    "invoice_id": plan.invoice_id,
    "lines": [
      {
        "account_number": line["account_number"],
        "debit_amount": line["debit_amount"],
        "credit_amount": line["credit_amount"],
        **({"line_description": line["line_description"]} if line.get("line_description") else {}),
      }
      for line in plan.lines
    ],
  }


# ── Collection ─────────────────────────────────────────────────────────────────────────────────────────────────────


def _error_message(err: BaseException) -> str:
  if isinstance(err, DBAPIError):
    return pg_error_message(err)
  return str(err) or "okänt fel"


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  async with session.begin_nested():
    return [pg_row(r) for r in (await session.execute(text(sql), params)).mappings().all()]


async def _read_rows(session: AsyncSession, what: str, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  """_rows, a refused read raised as 'Kontantmetodens bokslutsavgränsning kunde inte <what>: <error>'."""
  try:
    return await _rows(session, sql, params)
  except Exception as e:
    raise RuntimeError(f"Kontantmetodens bokslutsavgränsning kunde inte {what}: {_error_message(e)}") from e


# `:ids` as an array of uuids.
_IDS = "ANY(CAST(CAST(:ids AS text[]) AS uuid[]))"


@dataclass(frozen=True, slots=True)
class _CustomerAsOf:
  total_own: float
  customer_share_own: float
  has_deduction: bool
  outstanding_own: float
  basis: str


def _customer_outstanding_as_of(row: dict[str, Any], payments: PaymentsAsOf, as_of: str) -> _CustomerAsOf:
  """A customer invoice's outstanding on `as_of`, in its own currency: the reskontra's as-of rule measured against the
  customer share (under ROT/RUT the customer owes the total less the skattereduktion, #2248), floored for ROT/RUT."""
  total_own = _js_num(row.get("total"))
  share_input = {"total": total_own, "deduction_total": _js_num(row.get("deduction_total"))}
  has_deduction = abs(share_input["deduction_total"]) > 0
  customer_share_own = float(invoicing.invoice_customer_share(share_input))
  # A credit note resting at 'credited' is the migration's inert copy of a kreditfaktura the provider already netted
  # into the paid_amount of the invoice it credits: counting it again would book the credit twice.
  live_own = 0.0 if is_settled_credit_note(row) else float(invoicing.invoice_customer_outstanding(share_input, _js_num(row.get("paid_amount"))))
  as_of_result = _resolve_as_of(row, customer_share_own, live_own, payments, as_of)
  outstanding_own = float(as_of_result["outstanding"])
  if has_deduction:
    # Floored at zero on the invoice's own side, sign-aware so a credit note keeps its sign: an öre of over-collection
    # against a derived customer share is noise, not a fordran the company owes back.
    outstanding_own = min(0.0, outstanding_own) if total_own < 0 else max(0.0, outstanding_own)
  return _CustomerAsOf(total_own, customer_share_own, has_deduction, outstanding_own, as_of_result["basis"])


@dataclass(frozen=True, slots=True)
class _SupplierAsOf:
  # The invoice total and its outstanding on the day, signed (negative on a credit note), and their magnitudes.
  total_own: float
  total_abs: float
  outstanding_own: float
  outstanding_abs: float
  basis: str


def _supplier_outstanding_as_of(row: dict[str, Any], payments: PaymentsAsOf, as_of: str) -> _SupplierAsOf:
  """A supplier invoice's outstanding on `as_of`. The live outstanding is the maintained remaining_amount, a magnitude
  like the payment rows; both credit paths apply a kreditfaktura there and leave the credit note itself at 0."""
  sign = -1 if row.get("is_credit_note") else 1
  total_abs = abs(_js_num(row.get("total")))
  as_of_result = _resolve_as_of(row, total_abs, _js_num(row.get("remaining_amount")), payments, as_of)
  outstanding_abs = float(as_of_result["outstanding"])
  return _SupplierAsOf(total_abs * sign, total_abs, round_ore_double(outstanding_abs * sign), outstanding_abs, as_of_result["basis"])


def _resolve_as_of(row: dict[str, Any], total: float, live: float, payments: PaymentsAsOf, as_of: str) -> dict[str, Any]:
  return reports.resolve_outstanding_as_of({"id": row["id"], "paid_at": row.get("paid_at")}, total, live, payments, as_of)


async def _payments_as_of(session: AsyncSession, side: CarrySide, company_id: UUID | str, as_of: str) -> PaymentsAsOf:
  if side == "customer":
    return await reports.fetch_payments_as_of(session, "invoice_payments", "invoice_id", company_id, as_of)
  return await reports.fetch_payments_as_of(session, "supplier_invoice_payments", "supplier_invoice_id", company_id, as_of)


async def _with_credits_after(session: AsyncSession, side: CarrySide, company_id: UUID | str, as_of: str, payments: PaymentsAsOf) -> PaymentsAsOf:
  """A kreditfaktura dated after the day settled its original only then, so on the day the original was still open; the
  live state may already carry that credit, which would otherwise read as a settlement on the day."""
  credited = await reports.fetch_credited_after(session, "invoices" if side == "customer" else "supplier_invoices", company_id, as_of)
  return replace(payments, credited_after=frozenset(credited))


# Every supplier_invoices status in which the invoice can still be owed on period end; only 'reversed' (the registration
# was undone) is left out. A pg test pins this list against the supplier_invoices status CHECK.
KONTANTMETOD_CARRY_SUPPLIER_STATUSES: tuple[str, ...] = ("registered", "approved", "overdue", "disputed", "partially_paid", "paid", "credited")

# The statuses the legacy aggregate cut-off read, kept for legacy mode.
_LEGACY_CUTOFF_SUPPLIER_STATUSES = ("registered", "approved", "partially_paid", "paid", "credited")

_CASH_ENTRY_SOURCE: dict[str, str] = {"customer": "invoice_cash_payment", "supplier": "supplier_invoice_cash_payment"}


@dataclass(frozen=True, slots=True)
class LiveCarry:
  """A live carry of this period: its verifikat and the invoice it carries."""

  entry_id: str
  reference: str
  # A credit note's carry sits on the opposite side of 1510 / 2440.
  credit_note: bool = False


# {customer | supplier: {invoice id: its live carry}}
type LiveCarries = dict[str, dict[str, LiveCarry]]


@dataclass
class _CarryCandidate:
  side: CarrySide
  id: str
  reference: str
  invoice_date: str
  credited_invoice_id: str | None
  credit_note: bool
  outstanding_own: float
  # Customer share (customer) or signed total (supplier).
  full_own: float
  row: dict[str, Any]
  # See KontantmetodCarryDoc's deductionShare.
  deduction_share: bool = False

  @property
  def key(self) -> tuple[str, str]:
    return self.side, self.id


_INVOICES_SQL = """
  SELECT id, invoice_number, invoice_date, status, total, total_sek, vat_amount, vat_amount_sek, vat_treatment, delivery_country,
         credited_invoice_id, document_type, currency, exchange_rate, deduction_total, deduction_reclaimed_total, paid_amount, paid_at,
         journal_entry_id
    FROM invoices
   WHERE company_id = :c AND invoice_date <= CAST(CAST(:end AS text) AS date) AND status = ANY(CAST(:statuses AS text[]))
     AND (NOT CAST(:unlinked AS boolean) OR journal_entry_id IS NULL)
   ORDER BY id
"""

_SUPPLIER_INVOICES_SQL = """
  SELECT si.id, si.supplier_invoice_number, si.arrival_number, si.invoice_date, si.status, si.total, si.total_sek, si.vat_amount,
         si.vat_amount_sek, si.reverse_charge, si.reverse_charge_kind, si.is_credit_note, si.credited_invoice_id, si.currency, si.exchange_rate,
         si.remaining_amount, si.paid_at, si.registration_journal_entry_id, s.supplier_type,
         COALESCE((SELECT json_agg(json_build_object('account_number', i.account_number, 'line_total', i.line_total,
                                                     'vat_rate', i.vat_rate, 'reverse_charge_rate', i.reverse_charge_rate)
                                   ORDER BY i.sort_order, i.id)
                     FROM supplier_invoice_items i WHERE i.supplier_invoice_id = si.id), '[]'::json) AS items
    FROM supplier_invoices si
    LEFT JOIN suppliers s ON s.id = si.supplier_id
   WHERE si.company_id = :c AND si.invoice_date <= CAST(CAST(:end AS text) AS date) AND si.status = ANY(CAST(:statuses AS text[]))
     AND (NOT CAST(:unlinked AS boolean) OR si.registration_journal_entry_id IS NULL)
   ORDER BY si.id
"""


async def collect_kontantmetod_cutoff(
  session: AsyncSession,
  company_id: UUID | str,
  period_start: str,
  period_end: str,
  *,
  mode: Literal["per_invoice", "legacy"] = "per_invoice",
  live_carries: LiveCarries | None = None,
  legacy_cutoffs: Sequence[LegacyCutoffRef] = (),
  acknowledged_legacy_invoice_ids: Sequence[str] | None = None,
) -> CutoffCollection:
  """collectKontantmetodCutoff: every invoice still outstanding at `period_end`.

  Deliberately payment-DATE based, not the current remaining_amount: an invoice settled in January was still a fordran on
  31 December. The date comes from the reskontra's own as-of rule: payment rows first, then paid_at, and only when neither
  exists the live state, which is an assumption listed in `undated_settlements` (feedback seq 798354).

  Per-invoice mode reads only invoices with no verifikat link: a linked invoice already sits on 1510 / 2440, and carrying
  it would book it a second time. That filter is also what makes a re-run incremental. 'legacy' collects exactly as the
  legacy aggregate cut-off did (every invoice, linked or not, no carries).

  `live_carries` are this period's (the resume case of paid_before_posting), `legacy_cutoffs` the earlier year ends closed
  with a legacy cut-off, `acknowledged_legacy_invoice_ids` the legacy-covered invoices the byrå has decided to carry."""
  per_invoice = mode == "per_invoice"
  params = {"c": str(company_id), "end": period_end, "unlinked": per_invoice}
  # written_off: open on the day unless written off by then (below).
  invoice_statuses = [*OWED_INVOICE_STATUSES, "paid", "credited", "written_off"]
  # Per invoice, every supplier invoice still owed on period end is a skuld (BFL 5 kap 2 §), whatever its workflow state.
  supplier_statuses = list(KONTANTMETOD_CARRY_SUPPLIER_STATUSES if per_invoice else _LEGACY_CUTOFF_SUPPLIER_STATUSES)
  invoices = await _read_rows(session, "läsa reskontran", _INVOICES_SQL, {**params, "statuses": invoice_statuses})
  supplier_invoices = await _read_rows(session, "läsa reskontran", _SUPPLIER_INVOICES_SQL, {**params, "statuses": supplier_statuses})

  # A konstaterad kundförlust dated on or before period end took the claim out of the fordringar; one dated later leaves
  # it open on the day.
  if any(row["status"] == "written_off" for row in invoices):
    try:
      written_off = await invoices_written_off_as_of(session, company_id, period_end)
    except Exception as e:
      raise RuntimeError("Kontantmetodens bokslutsavgränsning kunde inte läsa kundförlusterna: " + _error_message(e)) from e
    invoices = [row for row in invoices if row["status"] != "written_off" or row["id"] not in written_off]

  try:
    invoice_payments = await _payments_as_of(session, "customer", company_id, period_end)
    supplier_payments = await _payments_as_of(session, "supplier", company_id, period_end)
  except PortStub:
    raise
  except Exception as e:
    raise RuntimeError("Kontantmetodens bokslutsavgränsning kunde inte läsa betalningar: " + _error_message(e)) from e
  try:
    invoice_payments = await _with_credits_after(session, "customer", company_id, period_end, invoice_payments)
    supplier_payments = await _with_credits_after(session, "supplier", company_id, period_end, supplier_payments)
  except PortStub:
    raise
  except Exception as e:
    raise RuntimeError("Kontantmetodens bokslutsavgränsning kunde inte läsa kreditfakturor: " + _error_message(e)) from e

  collection = CutoffCollection(receivables=[], payables=[], unknown_vat_treatment=[], stray_vat_on_zero_rate=[], undated_settlements=[])
  candidates: list[_CarryCandidate] = []
  # Paid ROT/RUT invoices whose Skatteverket share may still be unbooked (kontantmetodens two steps).
  deduction_share_rows: list[dict[str, Any]] = []
  for row in invoices:
    _collect_receivable(collection, candidates, deduction_share_rows, row, invoice_payments, company_id, period_end, per_invoice)

  # The company's momskoder, read once and only for a reverse-charge invoice: an item on an account that
  # reports ruta 20-24 itself takes no basis pair and that account's momssats (crm#1096).
  load_chart = chart_vat_treatments_loader(session, company_id)
  for row in supplier_invoices:
    chart = await load_chart() if row.get("reverse_charge") else {}
    _collect_payable(collection, candidates, row, supplier_payments, chart, period_end, per_invoice)

  # A kreditfaktura and the invoice it credits that are both still unlinked and together net to nothing on period end are
  # not carried: the pair is no fordran or skuld.
  netted = _netted_credit_pairs(candidates)
  carry_candidates = [c for c in candidates if c.key not in netted]

  # A supplier invoice with no rows names no cost account and no moms, so its carry cannot be built.
  def rowless(c: _CarryCandidate) -> bool:
    return c.side == "supplier" and not c.row.get("items")

  collection.rowless_supplier_invoices = [c.reference for c in carry_candidates if rowless(c)]
  carry_candidates = [c for c in carry_candidates if not rowless(c)]

  # Legacy-covered: an earlier legacy cut-off already took these into a momsdeklaration. Withheld unless acknowledged.
  if per_invoice and legacy_cutoffs and carry_candidates:
    acknowledged = set(acknowledged_legacy_invoice_ids or [])
    covered = await _find_legacy_covered(session, company_id, carry_candidates, legacy_cutoffs)
    collection.legacy_covered = [c for c in covered if c.invoice_id not in acknowledged]
    withheld = {(c.side, c.invoice_id) for c in collection.legacy_covered}
    carry_candidates = [c for c in carry_candidates if c.key not in withheld]

  if per_invoice:
    deduction_shares, manual = await _find_deduction_share_carries(session, company_id, period_start, period_end, deduction_share_rows)
    collection.rot_partial_manual.extend(m.reference for m in manual)
    collection.rot_partial_manual_invoices.extend(manual)
    collection.carries = await _load_carry_docs(session, company_id, [*carry_candidates, *deduction_shares])
    await _find_paid_before_posting(session, company_id, period_end, carry_candidates, live_carries, collection)

  log.info(
    "collected kontantmetoden cut-off",
    companyId=str(company_id),
    periodStart=period_start,
    periodEnd=period_end,
    mode=mode,
    receivables=len(collection.receivables),
    payables=len(collection.payables),
    carries=len(collection.carries),
    paidBeforePosting=len(collection.paid_before_posting),
    manual=len(collection.paid_before_posting_manual) + len(collection.rot_partial_manual),
    legacyCovered=len(collection.legacy_covered),
    undatedSettlements=len(collection.undated_settlements),
  )
  if collection.unknown_vat_treatment:
    log.warning("invoices without vat_treatment excluded from the cut-off", companyId=str(company_id), count=len(collection.unknown_vat_treatment))
  if collection.stray_vat_on_zero_rate:
    log.warning(
      "invoices with moms on a zero-rate treatment excluded from the cut-off", companyId=str(company_id), count=len(collection.stray_vat_on_zero_rate)
    )
  return collection


def _collect_receivable(
  collection: CutoffCollection,
  candidates: list[_CarryCandidate],
  deduction_share_rows: list[dict[str, Any]],
  row: dict[str, Any],
  payments: PaymentsAsOf,
  company_id: UUID | str,
  period_end: str,
  per_invoice: bool,
) -> None:
  """Sort one customer invoice into the collection. Credit notes reduce the receivable through their own negative
  totals."""
  # Offers and delivery notes are no fordran.
  if row.get("document_type") and row["document_type"] != "invoice":
    return
  total = _resolve_header_sek(row, "total", "total_sek")
  vat = _resolve_header_sek(row, "vat_amount", "vat_amount_sek")
  reference = row["invoice_number"] if row.get("invoice_number") is not None else ""
  as_of = _customer_outstanding_as_of(row, payments, period_end)
  settled = abs(as_of.outstanding_own - as_of.customer_share_own) >= ORE_TOLERANCE
  if as_of.basis == "assumed" and settled:
    collection.undated_settlements.append(reference or row["id"])
  reclaimed = abs(_js_num(row.get("deduction_reclaimed_total")))
  outstanding = 0.0 if as_of.total_own == 0 else round_ore_double(total * (as_of.outstanding_own / as_of.total_own))
  if abs(outstanding) < ORE_TOLERANCE:
    # The customer paid their share by period end; Skatteverket's may still be a fordran kontantmetoden has not booked.
    if (
      per_invoice
      and as_of.has_deduction
      and as_of.total_own > 0
      and not is_credit_note_document(row)
      and row["status"] not in ("credited", "written_off")
      and reclaimed < ORE_TOLERANCE
    ):
      deduction_share_rows.append({**row, "reference": reference, "customer_share_own": as_of.customer_share_own})
    return

  # Never guess the treatment: collect and refuse.
  treatment = row.get("vat_treatment")
  if not treatment:
    collection.unknown_vat_treatment.append(reference or row["id"])
    return

  # The moms share scaled to the part still outstanding, on the CUSTOMER share: under bokslutsmetoden the payment voucher
  # credits the full invoice moms when the customer pays their share (the 1513 leg carries no moms of its own).
  ratio = 0.0 if as_of.customer_share_own == 0 else as_of.outstanding_own / as_of.customer_share_own
  scaled_vat = round_ore_double(vat * ratio)
  # Moms on a treatment that cannot carry Swedish output moms is a real invoicing error: surfaced, not folded in.
  if not VILANDE_OUTPUT_VAT_ACCOUNTS.get(treatment) and abs(scaled_vat) >= ORE_TOLERANCE:
    collection.stray_vat_on_zero_rate.append(reference or row["id"])
    return
  collection.receivables.append(
    CutoffReceivable(
      id=row["id"],
      reference=reference,
      vat_treatment=treatment,
      goods_delivery_country=row.get("delivery_country"),
      outstanding=outstanding,
      vat=scaled_vat,
    )
  )
  if not per_invoice:
    return

  # ROT/RUT with anything settled on period end, or a deduction Skatteverket refused and that was booked back onto the
  # customer: the year-1 payment voucher already booked the moms and the 1513 share of what was paid, and no rule splits
  # the remainder. Manual.
  if as_of.has_deduction and (settled or reclaimed > 0):
    collection.rot_partial_manual.append(reference or row["id"])
    collection.rot_partial_manual_invoices.append(_rot_partial_manual_invoice(row, reference, as_of, reclaimed, scaled_vat))
    return
  # Paid beyond its share on period end: a credit balance owed back to the customer, not a fordran.
  if _sign(as_of.outstanding_own) != _sign(as_of.customer_share_own):
    log.warning("overpaid customer invoice on period end left out of the carry", companyId=str(company_id), invoiceId=row["id"])
    return
  candidates.append(
    _CarryCandidate(
      side="customer",
      id=row["id"],
      reference=reference or f"utkast {row['id'][:8]}",
      invoice_date=row["invoice_date"],
      credited_invoice_id=row.get("credited_invoice_id"),
      credit_note=is_credit_note_document(row),
      outstanding_own=as_of.outstanding_own,
      full_own=as_of.customer_share_own,
      row=row,
    )
  )


def _collect_payable(
  collection: CutoffCollection,
  candidates: list[_CarryCandidate],
  row: dict[str, Any],
  payments: PaymentsAsOf,
  chart: dict[str, dict[str, Any]],
  period_end: str,
  per_invoice: bool,
) -> None:
  """Sort one supplier invoice into the collection."""
  sign = -1 if row.get("is_credit_note") else 1
  total = abs(_resolve_header_sek(row, "total", "total_sek")) * sign
  vat = abs(_resolve_header_sek(row, "vat_amount", "vat_amount_sek")) * sign
  reference = row["supplier_invoice_number"] if row.get("supplier_invoice_number") is not None else ""
  as_of = _supplier_outstanding_as_of(row, payments, period_end)
  total_own = as_of.total_own
  if as_of.basis == "assumed" and abs(as_of.outstanding_abs - as_of.total_abs) >= ORE_TOLERANCE:
    collection.undated_settlements.append(reference or row["id"])
  outstanding = 0.0 if total_own == 0 else round_ore_double(total * (as_of.outstanding_own / total_own))
  if abs(outstanding) < ORE_TOLERANCE:
    return

  ratio = 0.0 if total_own == 0 else as_of.outstanding_own / total_own
  items = row.get("items") or []
  reverse_charge_groups: list[dict[str, Any]] | None = None
  if row.get("reverse_charge"):
    supplier_type = row.get("supplier_type")
    if supplier_type not in _SUPPLIER_TYPES:
      name = row["supplier_invoice_number"] if row.get("supplier_invoice_number") is not None else row["id"]
      raise ValueError(f"Leverantörsfaktura {name} med omvänd skattskyldighet saknar giltig leverantörstyp")
    groups: dict[float, dict[str, float]] = {}
    for item in items:
      on_account = reverse_charge_on_account(
        str(item.get("account_number") or ""),
        resolve_reverse_charge_rate(
          {
            "vat_rate": None if item.get("vat_rate") is None else _js_num(item["vat_rate"]),
            "reverse_charge_rate": None if item.get("reverse_charge_rate") is None else _js_num(item["reverse_charge_rate"]),
          }
        ),
        chart,
      )
      item_base = 0.0 if total_own == 0 else round_ore_double(abs(_js_num(item.get("line_total"))) * abs(total / total_own) * ratio)
      group = groups.setdefault(on_account["rate"], {"base": 0.0, "nonBasisBase": 0.0})
      group["base"] = round_ore_double(group["base"] + item_base)
      if on_account["basisPair"]:
        group["nonBasisBase"] = round_ore_double(group["nonBasisBase"] + item_base)
    kind = supplier_invoice_reverse_charge_kind(supplier_type, row.get("reverse_charge_kind"))
    reverse_charge_groups = [
      {"rate": rate, "base": group["base"] * sign, "nonBasisBase": group["nonBasisBase"] * sign, "kind": kind} for rate, group in groups.items()
    ]
  collection.payables.append(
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
  if not per_invoice:
    return
  candidates.append(
    _CarryCandidate(
      side="supplier",
      id=row["id"],
      reference=reference or f"ankomstnr {row['arrival_number'] if row.get('arrival_number') is not None else row['id']}",
      invoice_date=row["invoice_date"],
      credited_invoice_id=row.get("credited_invoice_id"),
      credit_note=bool(row.get("is_credit_note")),
      outstanding_own=as_of.outstanding_own,
      full_own=total_own,
      row=row,
    )
  )


async def _find_deduction_share_carries(
  session: AsyncSession, company_id: UUID | str, period_start: str, period_end: str, rows: list[dict[str, Any]]
) -> tuple[list[_CarryCandidate], list[RotPartialManualInvoice]]:
  """Kontantmetodens two steps at the year end (BFL 5 kap 2 §; ML 2023:200 7 kap. 16 §). A ROT/RUT invoice the customer
  paid in the year booked only the customer's share; Skatteverket's is booked by its payout. When the payout had not come
  by period end that share was a fordran on the day and is carried here, on 1513 with its revenue and moms, linked so the
  year-2 payout clears 1513 like any fakturamodellen claim.

  The same positive evidence as the payout's: live kontantmetod payment verifikat dated in the period, none of them with a
  1513 line (one booked before the two steps already holds the share on 1513). Then by the invoice's begäran settled in
  the period: none, the whole share is carried; paid in full, the payout booked it; paid in part, the refused rest is the
  customer's now, listed for a manual carry with that rest as the open customer share."""
  if not rows:
    return [], []
  ids = {"c": str(company_id), "ids": [row["id"] for row in rows]}
  vouchers_by_invoice: dict[str, list[str]] = {}
  for payment in await _read_rows(
    session,
    "läsa betalningarna",
    f"SELECT invoice_id, journal_entry_id FROM invoice_payments WHERE company_id = :c AND invoice_id = {_IDS} AND journal_entry_id IS NOT NULL",
    ids,
  ):
    vouchers_by_invoice.setdefault(payment["invoice_id"], []).append(payment["journal_entry_id"])
  items_by_invoice: dict[str, list[dict[str, Any]]] = {}
  for item in await _read_rows(
    session,
    "läsa begäran om utbetalning",
    f"""
      SELECT i.invoice_id, i.decided_amount, r.status, r.decided_total, r.settlement_journal_entry_id
        FROM rot_rut_payout_request_items i
        JOIN rot_rut_payout_requests r ON r.id = i.request_id
       WHERE r.company_id = :c AND i.invoice_id = {_IDS}
    """,
    ids,
  ):
    items_by_invoice.setdefault(item["invoice_id"], []).append(item)

  payment_ids = {voucher for vouchers in vouchers_by_invoice.values() for voucher in vouchers}
  settlement_ids = {item["settlement_journal_entry_id"] for items in items_by_invoice.values() for item in items if item["settlement_journal_entry_id"]}
  live = {
    entry["id"]: entry
    for entry in await _read_rows(
      session,
      "läsa verifikaten",
      f"""
        SELECT e.id, e.source_type, e.entry_date,
               EXISTS (SELECT 1 FROM journal_entry_lines l WHERE l.journal_entry_id = e.id AND l.account_number = :skv) AS holds_share
          FROM journal_entries e
         WHERE e.company_id = :c AND e.id = {_IDS} AND e.status = 'posted' AND e.reversed_by_id IS NULL
      """,
      {"c": str(company_id), "ids": sorted(payment_ids | settlement_ids), "skv": _ROT_RUT_RECEIVABLE_ACCOUNT},
    )
  }

  def in_period(entry: dict[str, Any]) -> bool:
    return period_start <= entry["entry_date"] <= period_end

  carries: list[_CarryCandidate] = []
  manual: list[RotPartialManualInvoice] = []
  for row in rows:
    invoice_id, reference = row["id"], row["reference"]
    own = [live[voucher] for voucher in vouchers_by_invoice.get(invoice_id, []) if voucher in live]
    if not any(entry["source_type"] == _CASH_ENTRY_SOURCE["customer"] for entry in own):
      continue
    if any(entry["holds_share"] or not in_period(entry) for entry in own):
      continue

    items = items_by_invoice.get(invoice_id, [])
    settled = [
      item
      for item in items
      if item["status"] not in ("cancelled", "rejected")
      and item["settlement_journal_entry_id"] in live
      and in_period(live[item["settlement_journal_entry_id"]])
    ]
    if not settled:
      carries.append(
        _CarryCandidate(
          side="customer",
          id=invoice_id,
          reference=reference or f"utkast {invoice_id[:8]}",
          invoice_date=row["invoice_date"],
          credited_invoice_id=None,
          credit_note=False,
          outstanding_own=0,
          full_own=row["customer_share_own"],
          row=row,
          deduction_share=True,
        )
      )
      continue
    if all(item["status"] == "paid" for item in settled):
      continue

    # Paid in part in the period: the refused rest is the customer's.
    paid: float | None = 0.0
    for item in settled:
      amount = item["decided_amount"] if item["decided_amount"] is not None else (item["decided_total"] if len(items) == 1 else None)
      paid = None if paid is None or amount is None else round_ore_double(paid + _js_num(amount))
    deduction = abs(_js_num(row.get("deduction_total")))
    manual.append(
      RotPartialManualInvoice(
        invoice_id=invoice_id,
        reference=reference or invoice_id,
        credit_note=False,
        open_customer_share_sek=None if paid is None else round_ore_double(max(0.0, deduction - paid)),
        open_deduction_sek=0,
        open_part_has_vat=abs(_js_num(row.get("vat_amount"))) >= ORE_TOLERANCE,
      )
    )
  return carries, manual


def _rot_partial_manual_invoice(row: dict[str, Any], reference: str, as_of: _CustomerAsOf, reclaimed: float, open_vat_sek: float) -> RotPartialManualInvoice:
  """What a manual carry of a ROT/RUT invoice is checked against."""

  def to_sek(amount: float) -> float | None:
    try:
      return round_ore_double(abs(float(header_to_sek_or_throw(abs(amount), None, row.get("currency") or "SEK", row.get("exchange_rate")))))
    except InvoiceFxRateMissingError:
      return None

  open_ratio = 0.0 if as_of.customer_share_own == 0 else min(1.0, abs(as_of.outstanding_own) / abs(as_of.customer_share_own))
  deduction_left = max(0.0, abs(_js_num(row.get("deduction_total"))) - reclaimed)
  return RotPartialManualInvoice(
    invoice_id=row["id"],
    reference=reference or row["id"],
    credit_note=is_credit_note_document(row),
    open_customer_share_sek=to_sek(as_of.outstanding_own),
    open_deduction_sek=to_sek(round_ore_double(deduction_left * open_ratio)) or 0,
    open_part_has_vat=abs(open_vat_sek) >= ORE_TOLERANCE,
  )


def _netted_credit_pairs(candidates: list[_CarryCandidate]) -> set[tuple[str, str]]:
  """Keys of credit notes and originals that net to nothing."""
  by_key = {c.key: c for c in candidates}
  credits_by_original: dict[tuple[str, str], list[_CarryCandidate]] = {}
  for c in candidates:
    if c.credit_note and c.credited_invoice_id and (c.side, c.credited_invoice_id) in by_key:
      credits_by_original.setdefault((c.side, c.credited_invoice_id), []).append(c)
  netted: set[tuple[str, str]] = set()
  for original, credit_notes in credits_by_original.items():
    credited = 0.0
    for c in credit_notes:
      credited += c.outstanding_own
    if abs(round_ore_double(by_key[original].outstanding_own + credited)) < ORE_TOLERANCE:
      netted.update((original, *(c.key for c in credit_notes)))
  return netted


async def _find_legacy_covered(
  session: AsyncSession, company_id: UUID | str, candidates: list[_CarryCandidate], legacy_cutoffs: Sequence[LegacyCutoffRef]
) -> list[LegacyCoveredInvoice]:
  """The candidates an earlier legacy cut-off covered: dated on or before that period's end and outstanding on it, by the
  same as-of rule."""
  covered: dict[tuple[str, str], LegacyCoveredInvoice] = {}
  sides: tuple[CarrySide, ...] = ("customer", "supplier")
  for cutoff in sorted(legacy_cutoffs, key=lambda c: c.period_end):
    for side in sides:
      if not (cutoff.receivable if side == "customer" else cutoff.payable):
        continue
      affected = [c for c in candidates if c.side == side and c.invoice_date <= cutoff.period_end and c.key not in covered]
      if not affected:
        continue
      try:
        payments = await _payments_as_of(session, side, company_id, cutoff.period_end)
        payments = await _with_credits_after(session, side, company_id, cutoff.period_end, payments)
      except PortStub:
        raise
      except Exception as e:
        raise RuntimeError("Kontantmetodens bokslutsavgränsning kunde inte läsa en tidigare avgränsnings betalningar: " + _error_message(e)) from e
      for c in affected:
        outstanding_as_of = _customer_outstanding_as_of if side == "customer" else _supplier_outstanding_as_of
        if abs(outstanding_as_of(c.row, payments, cutoff.period_end).outstanding_own) >= ORE_TOLERANCE:
          covered[c.key] = LegacyCoveredInvoice(side=side, invoice_id=c.id, reference=c.reference, legacy_period_end=cutoff.period_end)
  return list(covered.values())


async def _load_carry_docs(session: AsyncSession, company_id: UUID | str, candidates: list[_CarryCandidate]) -> list[KontantmetodCarryDoc]:
  """The full invoice rows (with items) the carry builders need."""
  customer_ids = [c.id for c in candidates if c.side == "customer"]
  supplier_ids = [c.id for c in candidates if c.side == "supplier"]
  rows: dict[tuple[str, str], dict[str, Any]] = {}
  if customer_ids:
    for row in await _read_rows(
      session,
      "läsa fakturorna",
      f"""
        SELECT i.*, COALESCE((SELECT json_agg(ii ORDER BY ii.sort_order, ii.id) FROM invoice_items ii WHERE ii.invoice_id = i.id), '[]'::json) AS items
          FROM invoices i WHERE i.company_id = :c AND i.id = {_IDS}
      """,
      {"c": str(company_id), "ids": customer_ids},
    ):
      rows["customer", row["id"]] = row
  if supplier_ids:
    for row in await _read_rows(
      session,
      "läsa leverantörsfakturorna",
      f"""
        SELECT si.*, s.supplier_type,
               COALESCE((SELECT json_agg(ii ORDER BY ii.sort_order, ii.id) FROM supplier_invoice_items ii WHERE ii.supplier_invoice_id = si.id),
                        '[]'::json) AS items
          FROM supplier_invoices si
          LEFT JOIN suppliers s ON s.id = si.supplier_id
         WHERE si.company_id = :c AND si.id = {_IDS}
      """,
      {"c": str(company_id), "ids": supplier_ids},
    ):
      rows["supplier", row["id"]] = row

  # The company's momskoder, read once and only for a reverse-charge invoice.
  load_chart = chart_vat_treatments_loader(session, company_id)
  docs: list[KontantmetodCarryDoc] = []
  for c in candidates:
    found = rows.get(c.key)
    if found is None:
      kind = "Faktura" if c.side == "customer" else "Leverantörsfaktura"
      raise RuntimeError(f"{kind} {c.reference} kunde inte läsas för årsomföringen")
    doc: KontantmetodCarryDoc = {
      "side": c.side,
      "invoice": found,
      "reference": c.reference,
      "creditNote": c.credit_note,
      "outstandingOwn": c.outstanding_own,
    }
    if c.side == "customer":
      doc["customerShareOwn"] = c.full_own
      if c.deduction_share:
        doc["deductionShare"] = True
    else:
      supplier_type = str(found.get("supplier_type") or "")
      doc["items"] = found["items"]
      doc["supplierType"] = supplier_type
      doc["chart"] = await load_chart() if is_supplier_invoice_reverse_charge(found, supplier_type) else None
      doc["totalOwn"] = c.full_own
    docs.append(doc)
  return docs


async def _find_paid_before_posting(
  session: AsyncSession,
  company_id: UUID | str,
  period_end: str,
  candidates: list[_CarryCandidate],
  live_carries: LiveCarries | None,
  collection: CutoffCollection,
) -> None:
  """Collect the invoices open on period end that were paid after it through a verifikat that booked revenue or cost and
  moms at payment: the unlinked candidates about to be carried, and the invoices already carried (the resume case)."""
  # What is known of the invoice, and its carry verifikat when it is carried already.
  targets: dict[tuple[str, str], tuple[LiveCarry, str | None]] = {
    c.key: (LiveCarry(entry_id="", reference=c.reference, credit_note=c.credit_note), None) for c in candidates
  }
  for side, carries in (live_carries or {}).items():
    for invoice_id, carry in carries.items():
      targets[side, invoice_id] = (carry, carry.entry_id)
  if not targets:
    return

  params = {"c": str(company_id), "end": period_end}
  after = "läsa betalningar efter periodens slut"
  sides: tuple[tuple[CarrySide, str, str], ...] = (
    ("customer", "invoice_payments", "invoice_id"),
    ("supplier", "supplier_invoice_payments", "supplier_invoice_id"),
  )
  relevant: list[tuple[CarrySide, dict[str, Any]]] = []
  for side, table, column in sides:
    sql = f"""
      SELECT id, {column} AS invoice_id, journal_entry_id, amount FROM {table}
       WHERE company_id = :c AND payment_date > CAST(CAST(:end AS text) AS date) ORDER BY id
    """
    relevant.extend((side, row) for row in await _read_rows(session, after, sql, params) if (side, row["invoice_id"]) in targets)
  if not relevant:
    return

  entry_params = {"c": str(company_id), "ids": sorted({row["journal_entry_id"] for _, row in relevant if row["journal_entry_id"]})}
  entries = {
    entry["id"]: entry
    for entry in await _read_rows(
      session,
      "läsa betalningsverifikat",
      f"""
        SELECT e.id, e.status, e.source_type, e.source_id, e.entry_date,
               COALESCE((SELECT json_agg(json_build_object('account_number', l.account_number, 'debit_amount', l.debit_amount,
                                                           'credit_amount', l.credit_amount))
                           FROM journal_entry_lines l WHERE l.journal_entry_id = e.id), '[]'::json) AS lines,
               (SELECT count(*) FROM invoice_payments p WHERE p.company_id = e.company_id AND p.journal_entry_id = e.id)
               + (SELECT count(*) FROM supplier_invoice_payments p WHERE p.company_id = e.company_id AND p.journal_entry_id = e.id) AS payment_rows
          FROM journal_entries e WHERE e.company_id = :c AND e.id = {_IDS}
      """,
      entry_params,
    )
  }

  for side, row in relevant:
    invoice_id, entry_id = row["invoice_id"], row["journal_entry_id"]
    target, carry_entry_id = targets[side, invoice_id]

    def list_manual(
      entry: dict[str, Any] | None,
      reason: Literal["shared_verifikat", "not_generated_cash_entry", "no_verifikat"],
      *,
      base: tuple[CarrySide, str, str, str] = (side, invoice_id, target.reference, row["id"]),
    ) -> None:
      collection.paid_before_posting_manual.append(
        PaidBeforePostingManual(
          side=base[0],
          invoice_id=base[1],
          reference=base[2],
          entry_id=entry["id"] if entry else None,
          entry_date=entry["entry_date"] if entry else None,
          payment_row_id=base[3],
          reason=reason,
        )
      )

    if not entry_id:
      # No verifikat behind the payment: nothing clears the 1510 / 2440 the carry books. Listed until it is booked as a
      # clearing.
      list_manual(None, "no_verifikat")
      continue
    entry = entries.get(entry_id)
    # Reversed or corrected already, or not visible: nothing left to correct.
    if entry is None or entry["status"] != "posted":
      continue
    if entry["source_type"] != _CASH_ENTRY_SOURCE[side] or entry["source_id"] != invoice_id:
      # Judged by its lines, never by its source_type: a manual, SIE or bank verifikat linked to the invoice is the
      # intended shape only when it clears what the carry books and books nothing else. One that books Dr 1930 / Cr 3001 /
      # Cr 2611 declares the moms again in year 2 and stays listed until it is stornoed or corrected.
      if not is_carry_clearing_verifikat(side, target.credit_note, entry["lines"]):
        list_manual(entry, "not_generated_cash_entry")
      continue
    if entry["payment_rows"] != 1:
      list_manual(entry, "shared_verifikat")
      continue
    collection.paid_before_posting.append(
      PaidBeforePosting(
        side=side,
        invoice_id=invoice_id,
        reference=target.reference,
        entry_id=entry_id,
        entry_date=entry["entry_date"],
        payment_row_id=row["id"],
        payment_amount=abs(_js_num(row["amount"])),
        carry_entry_id=carry_entry_id,
      )
    )


# ── Assessment ─────────────────────────────────────────────────────────────────────────────────────────────────────


async def assess_kontantmetod_cutoff(
  session: AsyncSession,
  company_id: UUID | str,
  period: dict[str, Any],
  next_fiscal_period_id: str | None,
  entity_type: str,
  *,
  acknowledged_legacy_invoice_ids: Sequence[str] | None = None,
) -> KontantmetodCutoffAssessment:
  """assessKontantmetodCutoff: what is left to carry, what is left to correct, what needs a person, and whether the
  cut-off of one closing period is complete.

  A period that already holds a posted legacy cut-off is judged by the legacy inspector exactly as before. Every other
  period is per invoice: the collection's carries become one plan each."""
  markers = await _read_rows(
    session,
    "kontrolleras",
    """
      SELECT m.kind, m.fiscal_period_id, m.invoice_id, m.supplier_invoice_id, m.journal_entry_id, e.entry_date
        FROM kontantmetod_cutoff_entries m
        JOIN journal_entries e ON e.id = m.journal_entry_id
       WHERE m.company_id = :c AND e.status = 'posted'
       ORDER BY m.id
    """,
    {"c": str(company_id)},
  )
  period_id, period_start, period_end = str(period["id"]), period["period_start"], period["period_end"]
  aggregates = [m for m in markers if m["kind"] in ("receivable", "payable")]

  # Earlier year ends closed with a legacy cut-off: the aggregate verifikat is dated on that period's end.
  legacy_by_period: dict[str, LegacyCutoffRef] = {}
  for marker in aggregates:
    if marker["fiscal_period_id"] == period_id or marker["entry_date"] >= period_start:
      continue
    ref = legacy_by_period.setdefault(
      marker["fiscal_period_id"],
      LegacyCutoffRef(fiscal_period_id=marker["fiscal_period_id"], period_end=marker["entry_date"], receivable=False, payable=False),
    )
    if marker["kind"] == "receivable":
      ref.receivable = True
    else:
      ref.payable = True
  legacy_cutoffs = sorted(legacy_by_period.values(), key=lambda ref: ref.period_end)

  if any(m["fiscal_period_id"] == period_id for m in aggregates):
    collection = sorted_cutoff_collection(await collect_kontantmetod_cutoff(session, company_id, period_start, period_end, mode="legacy"))
    lines = build_cutoff_lines(collection.receivables, collection.payables, entity_type)
    postings = await inspect_kontantmetod_cutoff_postings(session, company_id, period_id, next_fiscal_period_id or "", period_end, lines)
    return KontantmetodCutoffAssessment(
      mode="legacy",
      collection=collection,
      plans=[],
      lines=lines,
      postings=postings,
      complete=postings.complete and not collection.unknown_vat_treatment and not collection.stray_vat_on_zero_rate,
      legacy_cutoffs=legacy_cutoffs,
    )

  # Live carries of this period: posted, and the invoice link still points at the carry (a stornoed carry released it).
  live_carries = await _resolve_live_carries(session, company_id, [m for m in markers if m["fiscal_period_id"] == period_id])
  collection = sorted_cutoff_collection(
    await collect_kontantmetod_cutoff(
      session,
      company_id,
      period_start,
      period_end,
      live_carries=live_carries,
      legacy_cutoffs=legacy_cutoffs,
      acknowledged_legacy_invoice_ids=acknowledged_legacy_invoice_ids,
    )
  )
  plans = [build_kontantmetod_carry_plan(doc, entity_type) for doc in collection.carries]
  complete = not (
    plans
    or collection.paid_before_posting
    or collection.paid_before_posting_manual
    or collection.rot_partial_manual
    or collection.legacy_covered
    or collection.rowless_supplier_invoices
    or collection.unknown_vat_treatment
    or collection.stray_vat_on_zero_rate
  )
  return KontantmetodCutoffAssessment(
    mode="per_invoice",
    collection=collection,
    plans=plans,
    lines=_empty_cutoff_lines(),
    postings=KontantmetodCutoffPostingStatus(
      complete=complete,
      has_any=any(live_carries.values()),
      receivable_entry_id=None,
      receivable_reversal_id=None,
      payable_entry_id=None,
      payable_reversal_id=None,
      missing=[],
      duplicates=[],
    ),
    complete=complete,
    legacy_cutoffs=legacy_cutoffs,
  )


async def _resolve_live_carries(session: AsyncSession, company_id: UUID | str, markers: list[dict[str, Any]]) -> LiveCarries:
  customer: dict[str, LiveCarry] = {}
  supplier: dict[str, LiveCarry] = {}
  customer_markers = {m["invoice_id"]: m for m in markers if m["kind"] == "receivable_invoice" and m["invoice_id"]}
  supplier_markers = {m["supplier_invoice_id"]: m for m in markers if m["kind"] == "payable_invoice" and m["supplier_invoice_id"]}
  if customer_markers:
    for row in await _read_rows(
      session,
      "läsa årsomförda fakturor",
      f"SELECT id, invoice_number, journal_entry_id, total, credited_invoice_id FROM invoices WHERE company_id = :c AND id = {_IDS}",
      {"c": str(company_id), "ids": list(customer_markers)},
    ):
      if row["journal_entry_id"] in {m["journal_entry_id"] for m in markers if m["invoice_id"] == row["id"]}:
        reference = row["invoice_number"] if row["invoice_number"] is not None else row["id"]
        customer[row["id"]] = LiveCarry(entry_id=row["journal_entry_id"], reference=reference, credit_note=is_credit_note_document(row))
  if supplier_markers:
    for row in await _read_rows(
      session,
      "läsa årsomförda leverantörsfakturor",
      f"""
        SELECT id, supplier_invoice_number, registration_journal_entry_id, is_credit_note
          FROM supplier_invoices WHERE company_id = :c AND id = {_IDS}
      """,
      {"c": str(company_id), "ids": list(supplier_markers)},
    ):
      if row["registration_journal_entry_id"] in {m["journal_entry_id"] for m in markers if m["supplier_invoice_id"] == row["id"]}:
        reference = row["supplier_invoice_number"] if row["supplier_invoice_number"] is not None else row["id"]
        supplier[row["id"]] = LiveCarry(entry_id=row["registration_journal_entry_id"], reference=reference, credit_note=bool(row["is_credit_note"]))
  return {"customer": customer, "supplier": supplier}


# ── Corrections: paid after period end, before the cut-off posted (edge case 1) ────────────────────────────────────

# Settlement-side accounts in class 3-8 a cash verifikat may keep in its rättelse.
_CORRECTION_KEEPABLE_RESULT_ACCOUNTS = frozenset({"3740", "3960", "7960", "6570"})


def _is_correction_keepable_account(account: str) -> bool:
  """An account the cash verifikat may keep in its rättelse: the bank or PSP leg (19xx, 1686, any other balance account
  the payment went through), öresavrundning (3740), a bank fee (6570) and kursdifferens (3960 / 7960). Never moms (26xx),
  the ROT/RUT fordran (1513) or revenue and cost: those belong to the carry."""
  if account.startswith("26") or account == _ROT_RUT_RECEIVABLE_ACCOUNT:
    return False
  if account[:1] in tuple("345678"):
    return account in _CORRECTION_KEEPABLE_RESULT_ACCOUNTS
  return True


def is_carry_clearing_verifikat(side: CarrySide, credit_note: bool, lines: Sequence[Mapping[str, Any]]) -> bool:
  """isCarryClearingVerifikat: whether a payment verifikat only CLEARS the receivable or payable a carry books: a net
  credit on 151x (customer) or a net debit on 244x (supplier), the opposite for a credit note, and every other line on an
  account the settlement may touch. Anything on revenue or cost, on 26xx moms, or a 151x / 244x movement the wrong way
  books the affärshändelse again, which for a carried invoice declares the moms a second time. Pure."""
  anchor_prefix = "151" if side == "customer" else "244"
  # The carry debits 1510 or credits 2440; its clearing moves the other way. A credit note mirrors both.
  clearing_sign = -1 if (side == "customer") != credit_note else 1
  anchor_net_ore = 0
  for line in lines:
    account = str(line.get("account_number") or "")
    if account.startswith(anchor_prefix):
      anchor_net_ore += _net_ore(line)
    elif not _is_correction_keepable_account(account):
      return False
  return _sign(anchor_net_ore) == clearing_sign


class KontantmetodCorrectionError(Exception):
  """Why a cash verifikat cannot be corrected by rule; the user corrects it by hand."""

  name = "KontantmetodCorrectionError"

  def __init__(self, message: str) -> None:
    super().__init__(message)
    self.message = message


def _correction_input_line(line: Mapping[str, Any]) -> dict[str, Any]:
  """A line as read back from journal_entry_lines, as the engine takes it: unset facts left out."""
  out: dict[str, Any] = {
    "account_number": line["account_number"],
    "debit_amount": _to_kronor(_to_ore(_js_num(line.get("debit_amount")))),
    "credit_amount": _to_kronor(_to_ore(_js_num(line.get("credit_amount")))),
  }
  for key in ("line_description", "currency", "tax_code"):
    if line.get(key):
      out[key] = line[key]
  for key in ("amount_in_currency", "exchange_rate"):
    if line.get(key) is not None:
      out[key] = _js_num(line[key])
  if line.get("dimensions"):
    out["dimensions"] = dict(line["dimensions"])
  return out


def build_paid_before_posting_correction_lines(args: Mapping[str, Any]) -> list[dict[str, Any]]:
  """buildPaidBeforePostingCorrectionLines: the rättelse lines for a cash verifikat E that booked revenue or cost and moms
  when an invoice the cut-off carries was paid after period end, from {side, reference, cashLines, carryLines,
  paymentAmount (the payment row's, in the invoice's currency; None is the whole carry)}. Pure.

  Exactly the clearing the faktureringsmetod payment door books for the same payment: E's settlement side stays, and
  everything E booked as the affärshändelse is replaced by one line that clears 1510 / 2440 at the amount the carry put
  there. A foreign invoice's difference is kursdifferens: 3960 (vinst) or 7960 (förlust).

    customer: Dr 19xx bank / Cr 1510 carried, ±3960/7960
    supplier: Dr 2440 carried / Cr 19xx bank, ±3960/7960

  The storno of E takes its revenue or cost and moms back out of E's own VAT period, so they are declared once, in the
  closed year, by the carry. Raises KontantmetodCorrectionError, naming the reason, when E is not that shape."""
  anchor_account = _CARRY_ANCHOR_ACCOUNT[args["side"]]
  carry_lines = args["carryLines"]
  anchors = [line for line in carry_lines if line["account_number"] == anchor_account]
  if len(anchors) != 1:
    raise KontantmetodCorrectionError(f"årsomföringen har {len(anchors)} rader på {anchor_account}, förväntade en")
  carry_anchor = anchors[0]
  anchor_net_ore = _net_ore(carry_anchor)
  if anchor_net_ore == 0:
    raise KontantmetodCorrectionError(f"årsomföringens rad på {anchor_account} saknar belopp")
  anchor_sek_ore = abs(anchor_net_ore)
  own = carry_anchor.get("amount_in_currency")
  foreign_amount = 0.0 if own is None else abs(_js_num(own))
  foreign = not is_ledger_currency((carry_anchor.get("currency") or "").upper()) and foreign_amount > 0
  open_own = foreign_amount if foreign else _to_kronor(anchor_sek_ore)

  payment_amount = None if args["paymentAmount"] is None else float(args["paymentAmount"])
  if payment_amount is None or abs(payment_amount - open_own) < ORE_TOLERANCE:
    clear_ore = anchor_sek_ore
  elif payment_amount > open_own:
    raise KontantmetodCorrectionError(
      f"betalningen ({js_number(round_ore_double(payment_amount))}) är större än det årsomförda beloppet ({js_number(round_ore_double(open_own))})"
    )
  else:
    # A part of the carried amount: at the carry's own rate, so the parts of several payments add up to the carry.
    clear_ore = int(js_math_round(anchor_sek_ore * (payment_amount / open_own))) if foreign else _to_ore(payment_amount)

  dropped = {line["account_number"] for line in carry_lines}
  lines: list[dict[str, Any]] = []
  for line in args["cashLines"]:
    account = line["account_number"]
    if account == anchor_account:
      raise KontantmetodCorrectionError(f"kontantverifikatet har redan en rad på {anchor_account}")
    if account in dropped:
      continue
    if not _is_correction_keepable_account(account):
      raise KontantmetodCorrectionError(f"kontantverifikatet har en rad på {account} som årsomföringen inte bokar")
    lines.append(_correction_input_line(line))
  if not lines:
    raise KontantmetodCorrectionError("kontantverifikatet saknar betalningsrad")

  document = "Kundfaktura" if args["side"] == "customer" else "Leverantörsfaktura"
  # The opposite side of the carry's anchor: a carried kundfordran (debit) is credited, a carried leverantörsskuld
  # (credit) debited; a credit note's carry the other way round.
  lines.append(
    _signed_line(
      anchor_account, "credit" if anchor_net_ore > 0 else "debit", clear_ore, f"{document} {args['reference']}: betald efter bokslut, mot årsomföringen"
    )
  )
  residual_ore = sum(_net_ore(line) for line in lines)
  if residual_ore != 0:
    if not foreign:
      raise KontantmetodCorrectionError(f"betalningen ({js_number(_to_kronor(abs(residual_ore)))} kr) stämmer inte med det årsomförda beloppet")
    lines.append(
      _signed_line("3960", "credit", residual_ore, "Valutakursvinst") if residual_ore > 0 else _signed_line("7960", "debit", -residual_ore, "Valutakursförlust")
    )
  return lines


@dataclass
class PaidBeforePostingCorrectionPreview:
  """One correction as the preview shows it, and as it posts."""

  side: CarrySide
  invoice_id: str
  reference: str
  # The cash verifikat E that is stornoed.
  entry_id: str
  entry_date: str
  # The carry this correction clears against; None when the run posts it first.
  carry_entry_id: str | None
  # The storno: E's lines, debit and credit swapped.
  storno_lines: list[dict[str, Any]]
  # The rättelse that replaces E.
  corrected_lines: list[dict[str, Any]]


@dataclass
class PaidBeforePostingCorrectionRefusal:
  """A correction the rule cannot make: KONTANTMETOD_CUTOFF_PAID_BEFORE_POSTING_MANUAL."""

  side: CarrySide
  invoice_id: str
  reference: str
  entry_id: str
  entry_date: str
  reason: str


@dataclass
class PaidBeforePostingCorrections:
  corrections: list[PaidBeforePostingCorrectionPreview] = field(default_factory=list)
  refusals: list[PaidBeforePostingCorrectionRefusal] = field(default_factory=list)


async def _load_entries_with_lines(session: AsyncSession, company_id: UUID | str, ids: Sequence[str]) -> dict[str, dict[str, Any]]:
  rows = await _read_rows(
    session,
    "läsa verifikat",
    f"""
      SELECT e.id, e.status, e.entry_date, e.voucher_series, e.voucher_number,
             COALESCE((SELECT json_agg(l ORDER BY l.sort_order, l.id) FROM journal_entry_lines l WHERE l.journal_entry_id = e.id), '[]'::json) AS lines
        FROM journal_entries e WHERE e.company_id = :c AND e.id = {_IDS}
    """,
    {"c": str(company_id), "ids": sorted(set(ids))},
  )
  return {row["id"]: row for row in rows}


async def preview_paid_before_posting_corrections(
  session: AsyncSession, company_id: UUID | str, items: Sequence[PaidBeforePosting], plans: Sequence[KontantmetodCarryPlan]
) -> PaidBeforePostingCorrections:
  """previewPaidBeforePostingCorrections: what each correction in `items` would post, or why it cannot be made by rule. An
  invoice not yet carried takes its carry lines from its plan (what the same run posts first); a carried one from its
  posted carry."""
  result = PaidBeforePostingCorrections()
  if not items:
    return result
  entry_ids = [item.entry_id for item in items] + [item.carry_entry_id for item in items if item.carry_entry_id]
  entries = await _load_entries_with_lines(session, company_id, entry_ids)
  plan_lines = {(plan.side, plan.invoice_id): plan.lines for plan in plans}

  for item in items:
    cash = entries.get(item.entry_id)
    if item.carry_entry_id:
      carry = entries.get(item.carry_entry_id)
      carry_lines = carry["lines"] if carry else None
    else:
      carry_lines = plan_lines.get((item.side, item.invoice_id))
    try:
      if cash is None or cash["status"] != "posted":
        raise KontantmetodCorrectionError("kontantverifikatet kunde inte läsas eller är inte längre bokfört")
      if carry_lines is None:
        raise KontantmetodCorrectionError("fakturan årsomförs inte i den här körningen")
      corrected_lines = build_paid_before_posting_correction_lines(
        {"side": item.side, "reference": item.reference, "cashLines": cash["lines"], "carryLines": carry_lines, "paymentAmount": item.payment_amount}
      )
    except KontantmetodCorrectionError as e:
      result.refusals.append(
        PaidBeforePostingCorrectionRefusal(
          side=item.side, invoice_id=item.invoice_id, reference=item.reference, entry_id=item.entry_id, entry_date=item.entry_date, reason=e.message
        )
      )
      continue
    result.corrections.append(
      PaidBeforePostingCorrectionPreview(
        side=item.side,
        invoice_id=item.invoice_id,
        reference=item.reference,
        entry_id=item.entry_id,
        entry_date=item.entry_date,
        carry_entry_id=item.carry_entry_id,
        storno_lines=_mirror_lines([_correction_input_line(line) for line in cash["lines"]]),
        corrected_lines=corrected_lines,
      )
    )
  return result


def paid_before_posting_correction_description(carry_voucher: str) -> str:
  """paidBeforePostingCorrectionDescription: verifikationstext of the rättelse, naming the carry it clears against."""
  return f"Rättelse: betald efter bokslut, årsomföring kontantmetoden (verifikat {carry_voucher})"


@dataclass
class CorrectedPayment:
  side: CarrySide
  invoice_id: str
  reference: str
  # The cash verifikat E, now reversed.
  entry_id: str
  storno_entry_id: str
  correction_entry_id: str


@dataclass
class FailedCorrection:
  side: CarrySide
  invoice_id: str
  reference: str
  entry_id: str
  # Registry code when the failure has one (a period lock, a DB refusal).
  code: str | None
  message: str


async def _correct_paid_before_posting(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  item: PaidBeforePosting,
  carry_entry_id: str,
  posting: Callable[[], dict[str, Any]] | None = None,
) -> CorrectedPayment | None:
  """Correct one cash verifikat E against its carry with correct_entry (BFL 5 kap 5 §: storno plus rättelse, both on E's
  own date). None when E is no longer posted: it was corrected already."""
  entries = await _load_entries_with_lines(session, company_id, [item.entry_id, carry_entry_id])
  if item.entry_id not in entries or entries[item.entry_id]["status"] != "posted":
    return None
  carry = entries.get(carry_entry_id)
  if carry is None or carry["status"] != "posted":
    raise KontantmetodCorrectionError("årsomföringen är inte bokförd")
  original = await engine.entry_with_lines(session, item.entry_id)
  if original is None:
    raise RuntimeError("Kontantverifikatet kunde inte läsas")
  corrected_lines = build_paid_before_posting_correction_lines(
    {
      "side": item.side,
      "reference": item.reference,
      "cashLines": original["lines"],
      "carryLines": carry["lines"],
      "paymentAmount": item.payment_amount,
    }
  )
  voucher = format_voucher(carry) if carry["voucher_number"] is not None else carry["id"]
  async with session.begin_nested():
    done = await posting_port.correct_journal_entry(
      session,
      company_id,
      user_id,
      entry_id=item.entry_id,
      **correction_business_events(
        entry_id=item.entry_id,
        occurred_on=today_iso_stockholm,
        link_basis=lambda: posting().get("linkBasis") if posting is not None else None,
        mapping_version=lambda: mapping_version("kontantmetodCutoff"),
      ),
      correction={
        "lines": corrected_lines,
        "options": {
          "preloaded_original": original,
          "description": paid_before_posting_correction_description(voucher),
          # The cut-off moves a right booking to its clearing account; the template it was booked from was not rejected.
          "keep_learned_templates": True,
        },
      },
    )
  return CorrectedPayment(
    side=item.side,
    invoice_id=item.invoice_id,
    reference=item.reference,
    entry_id=item.entry_id,
    storno_entry_id=done["reversal"]["id"],
    correction_entry_id=done["corrected"]["id"],
  )


# ── Posting ────────────────────────────────────────────────────────────────────────────────────────────────────────

# Carry verifikat posted per call: bounded so one run stays inside a request.
KONTANTMETOD_CUTOFF_CHUNK_SIZE = 100


@dataclass
class PostedCarry:
  side: CarrySide
  invoice_id: str
  reference: str
  entry_id: str


@dataclass
class CompensatedCarry(PostedCarry):
  # The storno on period_end that took the carry back out; None if it failed.
  storno_entry_id: str | None
  # Why the link was not recorded (CUTOFF_INVOICE_ALREADY_LINKED, ...).
  code: str


@dataclass
class PostKontantmetodCutoffResult:
  posted: list[PostedCarry] = field(default_factory=list)
  # Carries posted but not linked (lost a race, or the guard refused), stornoed.
  compensated: list[CompensatedCarry] = field(default_factory=list)
  # Cash verifikat booked at a payment after period end, corrected after the carry posted (edge case 1).
  corrected: list[CorrectedPayment] = field(default_factory=list)
  # The carry stands and stays linked; the invoice stays on paid_before_posting, so readiness keeps the blocker and a
  # re-run performs only the correction.
  correction_failed: list[FailedCorrection] = field(default_factory=list)
  # Plans not attempted in this call (beyond the chunk): run again.
  remaining: int = 0

  def posted_ids(self) -> dict[str, str]:
    ids = {f"carry_{p.invoice_id}": p.entry_id for p in self.posted}
    for c in self.compensated:
      ids[f"carry_{c.invoice_id}"] = c.entry_id
      if c.storno_entry_id:
        ids[f"storno_{c.invoice_id}"] = c.storno_entry_id
    return ids


class KontantmetodCutoffPartialError(Exception):
  """Part of the cut-off posted: `posted_ids` names what did (and each compensating storno)."""

  name = "KontantmetodCutoffPartialError"

  def __init__(self, message: str, posted_ids: dict[str, str], cause: BaseException | None) -> None:
    super().__init__(message)
    self.message = message
    self.posted_ids = posted_ids
    self.cause = cause


# The ordinary utgående moms accounts per treatment, and debiterad ingående moms, as the registration builders book them.
_CARRY_OUTPUT_VAT_TREATMENTS = {"2611": "standard_25", "2621": "reduced_12", "2631": "reduced_6"}
_CARRY_INPUT_VAT_ACCOUNT = "2641"


def carry_business_event_facts(plan: KontantmetodCarryPlan) -> dict[str, Any]:
  """carryBusinessEventFacts: what one carry verifikat states in its business event (year_end.closing): {amount, the 1510 /
  2440 leg; tax_amounts, the moms it books read off its own lines; manual_lines}. A customer carry states utgående moms
  per treatment; a supplier carry its ingående moms with no treatment. A reverse-charge pair states none. Magnitudes, so
  a credit note's carry states the moms it takes back. Pure."""
  net_ore_by_treatment: dict[str | None, int] = {}
  for line in plan.lines:
    account = line["account_number"]
    if plan.side == "customer" and account in _CARRY_OUTPUT_VAT_TREATMENTS:
      treatment: str | None = _CARRY_OUTPUT_VAT_TREATMENTS[account]
    elif plan.side == "supplier" and account == _CARRY_INPUT_VAT_ACCOUNT:
      treatment = None
    else:
      continue
    net_ore_by_treatment[treatment] = net_ore_by_treatment.get(treatment, 0) + _net_ore(line)
  return {
    "amount": plan.total,
    "tax_amounts": [
      {"tax": "vat", "treatment": treatment, "amount_sek": _to_kronor(abs(net_ore))} for treatment, net_ore in net_ore_by_treatment.items() if net_ore != 0
    ],
    "manual_lines": plan.mode == "manual",
  }


async def record_kontantmetod_cutoff_link(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: UUID | str,
  journal_entry_id: UUID | str,
  invoice_id: UUID | str | None = None,
  supplier_invoice_id: UUID | str | None = None,
) -> dict[str, Any]:
  """The record_kontantmetod_cutoff_link RPC (20261018131100): mark a posted year_end verifikat as the carry of one
  customer or supplier invoice and link the invoice to it, in one savepoint under a FOR UPDATE lock on the invoice.
  Returns the RPC's jsonb: {ok: True, marker_id, kind, journal_entry_id}, or {ok: False, code} with
  CUTOFF_LINK_INVALID_INPUT, CUTOFF_INVOICE_NOT_FOUND or CUTOFF_INVOICE_ALREADY_LINKED (details.journal_entry_id). The
  marker guard (guard_kontantmetod_cutoff_entry) raises when the verifikat is not a valid carry of the invoice."""
  if (invoice_id is None) == (supplier_invoice_id is None):
    return {"ok": False, "code": "CUTOFF_LINK_INVALID_INPUT"}
  if invoice_id is not None:
    kind, table, column, target = "receivable_invoice", "invoices", "journal_entry_id", str(invoice_id)
  else:
    kind, table, column, target = "payable_invoice", "supplier_invoices", "registration_journal_entry_id", str(supplier_invoice_id)
  entry_id = str(journal_entry_id)
  ids = {"c": str(company_id), "i": target}
  where = "id = CAST(CAST(:i AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)"

  async with session.begin_nested():
    row = (await session.execute(text(f"SELECT {column} FROM {table} WHERE {where} FOR UPDATE"), ids)).one_or_none()
    if row is None:
      return {"ok": False, "code": "CUTOFF_INVOICE_NOT_FOUND"}
    if row[0] is not None:
      return {"ok": False, "code": "CUTOFF_INVOICE_ALREADY_LINKED", "details": {"journal_entry_id": str(row[0])}}
    marker_id = await session.scalar(
      text("""
        INSERT INTO kontantmetod_cutoff_entries (company_id, fiscal_period_id, kind, journal_entry_id, invoice_id, supplier_invoice_id)
        VALUES (CAST(CAST(:c AS text) AS uuid), CAST(CAST(:p AS text) AS uuid), :kind, CAST(CAST(:e AS text) AS uuid),
                CAST(CAST(:customer AS text) AS uuid), CAST(CAST(:supplier AS text) AS uuid))
        RETURNING id
      """),
      {
        "c": str(company_id),
        "p": str(fiscal_period_id),
        "kind": kind,
        "e": entry_id,
        "customer": target if invoice_id is not None else None,
        "supplier": target if invoice_id is None else None,
      },
    )
    linked = await session.execute(
      text(f"UPDATE {table} SET {column} = CAST(CAST(:e AS text) AS uuid) WHERE {where} AND {column} IS NULL RETURNING id"), {**ids, "e": entry_id}
    )
    if len(linked.all()) != 1:
      # Locked and unlinked above, so only a trigger that swallows the UPDATE gets here: the marker goes with it.
      raise RuntimeError("record_kontantmetod_cutoff_link: the invoice link could not be written")
  return {"ok": True, "marker_id": str(marker_id), "kind": kind, "journal_entry_id": entry_id}


async def _create_entry(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: dict[str, Any], event: EventSource) -> dict[str, Any]:
  # Each verifikat is its own savepoint, as each was its own RPC in the TS: a refused one leaves the transaction usable
  # for the compensating storno and for what posted before it.
  async with session.begin_nested():
    return await posting_port.post_journal_entry(session, company_id, user_id, event=event, input_=input_)


async def _reverse_entry(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, entry_id: str, reversal_date: str, event: EventSource
) -> dict[str, Any]:
  async with session.begin_nested():
    return await posting_port.reverse_journal_entry(session, company_id, user_id, entry_id=entry_id, reversal_date=reversal_date, event=event)


async def _link_refusal(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str, plan: KontantmetodCarryPlan, entry_id: str) -> str | None:
  """Link the posted carry; why it could not be, or None."""
  customer = plan.side == "customer"
  try:
    result = await record_kontantmetod_cutoff_link(
      session, company_id, fiscal_period_id, entry_id, plan.invoice_id if customer else None, None if customer else plan.invoice_id
    )
  except Exception as e:
    return (pg_error_message(e) if isinstance(e, DBAPIError) else str(e)) or "CUTOFF_LINK_FAILED"
  return None if result.get("ok") else result.get("code") or "CUTOFF_LINK_FAILED"


def _error_code(err: Exception) -> str | None:
  code = pg_error_code(err) if isinstance(err, DBAPIError) else getattr(err, "code", None)
  return code if isinstance(code, str) else None


async def post_kontantmetod_cutoff(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  *,
  fiscal_period_id: str,
  period_end: str,
  plans: Sequence[KontantmetodCarryPlan],
  paid_before_posting: Sequence[PaidBeforePosting] = (),
  unknown_vat_treatment: Sequence[str] | None = None,
  stray_vat_on_zero_rate: Sequence[str] | None = None,
  chunk_size: int | None = None,
  posting: Callable[[], dict[str, Any]] | None = None,
) -> PostKontantmetodCutoffResult:
  """postKontantmetodCutoff: post the per-invoice carries, at most `chunk_size` per call.

  For each plan, in order: the engine posts the carry verifikat dated period_end (source_type 'year_end', source_id the
  closing period); record_kontantmetod_cutoff_link writes the marker and the invoice link. When it refuses or the marker
  guard raises, the carry is stornoed on period_end (BFL 5 kap 5 §: never deleted), a visible net-zero pair in the same
  VAT period; then the invoice's document is anchored to the carry, best effort.

  Then every cash verifikat in `paid_before_posting` whose invoice is carried (now or by an earlier run) is corrected with
  correct_entry, reported in `corrected` or `correction_failed`.

  A run is resumable by construction: a linked invoice drops out of the next collection. A failure to post stops the run;
  what already posted stays posted and linked, reported through KontantmetodCutoffPartialError (the caller must commit for
  it to stand). A carry that could neither be linked nor stornoed also stops the run: it stands unlinked, so a re-run
  would carry the invoice a second time.

  `posting` is what the door saw (its link basis) for the posting port's business events, read only while
  POSTING_EVENTS is on."""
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

  def carry_event(plan: KontantmetodCarryPlan) -> dict[str, Any]:
    return kontantmetod_cutoff_business_event(
      fiscal_period_id=fiscal_period_id,
      occurred_on=period_end,
      **carry_business_event_facts(plan),
      link_basis=posting().get("linkBasis") if posting is not None else None,
    )

  def storno_event() -> dict[str, Any]:
    return year_end_storno_business_event(
      fiscal_period_id=fiscal_period_id,
      occurred_on=today_iso_stockholm(),
      link_basis=system_derived_link_basis(posting() if posting is not None else None),
    )

  size = max(1, min(KONTANTMETOD_CUTOFF_CHUNK_SIZE if chunk_size is None else chunk_size, KONTANTMETOD_CUTOFF_CHUNK_SIZE))
  batch = plans[:size]
  result = PostKontantmetodCutoffResult(remaining=len(plans) - len(batch))

  for plan in batch:
    entry_input = {
      "fiscal_period_id": fiscal_period_id,
      "entry_date": period_end,
      "description": plan.description,
      "source_type": "year_end",
      "source_id": fiscal_period_id,
      "notes": plan.notes,
      "lines": plan.lines,
    }
    try:
      entry = await _create_entry(session, company_id, user_id, entry_input, partial(carry_event, plan))
    except Exception as e:
      if not result.posted and not result.compensated:
        raise
      raise KontantmetodCutoffPartialError(
        f"Årsomföringen avbröts vid faktura {plan.reference}: {len(result.posted)} verifikat bokförda, kör om för resten", result.posted_ids(), e
      ) from e

    refusal = await _link_refusal(session, company_id, fiscal_period_id, plan, entry["id"])
    if refusal is not None:
      facts = {"companyId": str(company_id), "entryId": entry["id"], "invoiceId": plan.invoice_id, "linkCode": refusal}
      compensated = CompensatedCarry(plan.side, plan.invoice_id, plan.reference, entry["id"], storno_entry_id=None, code=refusal)
      result.compensated.append(compensated)
      try:
        # Same date, so the pair nets to zero inside the closed year's final VAT period. No marker exists for this entry,
        # so the engine's carry checks do not apply to it.
        storno = await _reverse_entry(session, company_id, user_id, entry["id"], period_end, storno_event)
      except Exception as storno_error:
        log.error(  # noqa: TRY400 - the TS log.error, without a traceback
          "kontantmetod carry could not be linked AND its compensating storno failed: an unlinked carry stands, manual correction required",
          error=str(storno_error),
          **facts,
        )
        raise KontantmetodCutoffPartialError(
          f"Årsomföringen för faktura {plan.reference} kunde varken kopplas eller makuleras: rätta verifikatet manuellt innan du kör om",
          result.posted_ids(),
          storno_error,
        ) from storno_error
      log.warning("kontantmetod carry not linked; stornoed on period end", **facts)
      compensated.storno_entry_id = storno["id"]
      continue

    result.posted.append(PostedCarry(side=plan.side, invoice_id=plan.invoice_id, reference=plan.reference, entry_id=entry["id"]))
    # The invoice's archived document is the carry's underlag. Never raises.
    if plan.side == "customer":
      await customer_invoice_underlag.anchor_customer_invoice_document(session, company_id, plan.invoice_id, str(user_id))
    else:
      await supplier_invoice_underlag.anchor_supplier_invoice_document(session, company_id, plan.invoice_id)

  # Edge case 1, AFTER the carries: the rättelse clears the 1510 / 2440 the carry booked, so it can only post against a
  # carry that stands. A failure is reported and the run goes on; the next run performs only its correction.
  carried_now = {(p.side, p.invoice_id): p.entry_id for p in result.posted}
  for item in paid_before_posting:
    carry_entry_id = item.carry_entry_id or carried_now.get((item.side, item.invoice_id))
    if not carry_entry_id:
      continue
    try:
      corrected = await _correct_paid_before_posting(session, company_id, user_id, item, carry_entry_id, posting)
    except PortStub:
      raise
    except Exception as e:
      message = _error_message(e)
      log.warning(
        "kontantmetod cash verifikat not corrected; the carry stands, a re-run retries",
        companyId=str(company_id),
        invoiceId=item.invoice_id,
        entryId=item.entry_id,
        carryEntryId=carry_entry_id,
        error=message,
      )
      result.correction_failed.append(
        FailedCorrection(side=item.side, invoice_id=item.invoice_id, reference=item.reference, entry_id=item.entry_id, code=_error_code(e), message=message)
      )
      continue
    if corrected is not None:
      result.corrected.append(corrected)
  return result
