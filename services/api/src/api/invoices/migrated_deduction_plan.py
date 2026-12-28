"""What the post-migration deduction step does with one imported invoice (src/lib/invoices/migrated-deduction-plan.ts).

A Visma invoice issued under fakturamodellen (ROT, RUT, grön teknik) arrived without its deduction: the import had no slot for
it and Visma's SIE keeps the whole invoice on 1510, so the buyer reads as owing Skatteverket's share and the invoice can never
be requested here. plan_migrated_deduction decides, from the provider's invoice detail and the invoice as it stands:

- ApplyPlan: write the deduction (api.invoices.migrated_deduction_apply books debit 1513 / credit 1510 first), after which the
  invoice reads exactly like one issued here;
- StatusOnlyPlan: a part-paid import left at sent or overdue becomes partially_paid, nothing else changes;
- SkipPlan: nothing to do (no deduction, already applied, requested or refused at the provider);
- ReviewPlan: the invoice needs a person, the reason says why;
- DoubleRequestPlan: applied here earlier, and the provider has since sent it to Skatteverket.

Per the provider's claim state (Visma TaxDeductionStatus):

- open (0/1): the buyer paid nothing, apply with the status unchanged; paid part of their share, apply as partially_paid; paid
  all of it, apply as paid on the provider's payment date, unless the provider's remaining amount differs from ours or that
  payment year's begäran deadline has passed (HUSFL: 31 January the year after the payment), which go to review;
- requested (2): Skatteverket's payout arrives on 1510 where the provider booked it and is matched as an ordinary payment:
  never applied, only the status repair;
- rejected (3): the buyer owes it and it is already on 1510: same.

Pure: no I/O. The personnummer leaves here in plain text for the apply service to encrypt; it must never reach a response or
a log.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from functools import reduce
from operator import add
from typing import Any, Final, Literal

from api.common.zod import js_trim
from api.customers.personal_number_shape import expand_personnummer_to_12
from api.invoices.matchable_statuses import is_owed_invoice_status
from api.invoices.rot_rut_file import is_past_request_deadline
from api.invoices.rot_rut_rules import deduction_line_issues
from api.money import from_double, round_ore, to_double
from api.salary.personnummer import validate_personnummer

type DeductionType = Literal["rot", "rut", "gron_teknik"]

type MigratedDeductionReviewReason = Literal[
  "not_sek",
  "several_buyers",
  "personnummer",
  "rows_differ",
  "unmapped_work_type",
  "missing_hours",
  "missing_property",
  "deduction_not_whole_kronor",
  "deduction_exceeds_remaining",
  "provider_remaining_differs",
  "payment_date_missing",
  "past_deadline",
  "voucher_without_deduction",
]

type MigratedDeductionSkipReason = Literal["no_deduction", "requested_at_provider", "rejected_at_provider", "already_applied", "not_open"]


@dataclass(frozen=True, slots=True)
class PlanItem:
  id: str
  sort_order: int
  quantity: Decimal | None
  unit: str | None
  line_total: Decimal
  vat_amount: Decimal
  line_type: str | None = None
  deduction_type: str | None = None


@dataclass(frozen=True, slots=True)
class PlanInvoice:
  """`items`: every row, in sort order. `payment_count`: invoice_payments rows recorded here since the import.
  `reclassification_voucher_id`: the live rot_rut_reclassification voucher, when one exists."""

  id: str
  invoice_number: str | None
  status: str
  currency: str | None
  total: Decimal
  paid_amount: Decimal | None
  deduction_total: Decimal | None
  items: tuple[PlanItem, ...]
  payment_count: int
  reclassification_voucher_id: str | None


@dataclass(frozen=True, slots=True)
class PlanExpected:
  """The state apply_migrated_invoice_deduction refuses to move away from."""

  status: str
  total: Decimal
  paid_amount: Decimal
  payment_count: int
  item_count: int


@dataclass(frozen=True, slots=True)
class PlannedItemDeduction:
  id: str
  line_total: Decimal
  vat_amount: Decimal
  deduction_amount: Decimal
  labor_hours: Decimal | None
  work_type: str
  housing_designation: str | None = None
  apartment_number: str | None = None
  brf_org_number: str | None = None


@dataclass(frozen=True, slots=True)
class ApplyPlan:
  """outcome 'apply'. `personnummer`: 12 digits, plain text: encrypted before it leaves the server. `paid_on`: the day the
  buyer's whole share was paid; None while it is not. `reuse_voucher_id`: a voucher an earlier run posted before it
  stopped."""

  invoice_id: str
  deduction_type: DeductionType
  deduction_total: Decimal
  personnummer: str
  paid_on: str | None
  resulting_status: str
  expected: PlanExpected
  items: tuple[PlannedItemDeduction, ...]
  reuse_voucher_id: str | None = None


@dataclass(frozen=True, slots=True)
class StatusOnlyPlan:
  """outcome 'status_only': a part-paid import left at sent or overdue becomes partially_paid, nothing else changes."""

  invoice_id: str
  expected: PlanExpected


@dataclass(frozen=True, slots=True)
class SkipPlan:
  """outcome 'skip'."""

  invoice_id: str
  reason: MigratedDeductionSkipReason


@dataclass(frozen=True, slots=True)
class ReviewPlan:
  """outcome 'review'."""

  invoice_id: str
  reason: MigratedDeductionReviewReason
  deduction_type: DeductionType | None = None
  deduction_total: Decimal | None = None
  paid_on: str | None = None


@dataclass(frozen=True, slots=True)
class DoubleRequestPlan:
  """outcome 'double_request': applied here earlier, and the provider has since sent it to Skatteverket."""

  invoice_id: str
  deduction_total: Decimal


type MigratedDeductionPlan = ApplyPlan | StatusOnlyPlan | SkipPlan | ReviewPlan | DoubleRequestPlan

_HOUR_UNITS = re.compile(r"h|hr|hrs|tim|tim\.|timme|timmar|hour|hours", re.IGNORECASE | re.ASCII)
_MAX_LABOR_HOURS: Final = Decimal("999.99")
"""invoice_items.labor_hours is NUMERIC(5,2)."""
_BRF_ORG_NUMBER = re.compile(r"\d{6}-?\d{4}|16\d{10}", re.ASCII)
"""BRF orgnr as the invoice schema accepts it."""
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)

_LINE_ISSUE_REASON: Final[Mapping[str, MigratedDeductionReviewReason]] = {
  "workTypeMissing": "unmapped_work_type",
  "workTypeMismatch": "unmapped_work_type",
  "hoursMissing": "missing_hours",
  "gronTeknikWorkTypeMissing": "unmapped_work_type",
  "gronTeknikWorkTypeMismatch": "unmapped_work_type",
  "gronTeknikHoursMissing": "missing_hours",
  "gronTeknikMixed": "unmapped_work_type",
}


@dataclass(frozen=True, slots=True)
class _Property:
  housing_designation: str | None = None
  apartment_number: str | None = None
  brf_org_number: str | None = None


def _expected_of(invoice: PlanInvoice) -> PlanExpected:
  return PlanExpected(
    status=invoice.status,
    total=round_ore(invoice.total),
    paid_amount=round_ore(invoice.paid_amount or 0),
    payment_count=invoice.payment_count,
    item_count=len(invoice.items),
  )


def normalize_buyer_personnummer(value: str | None, now: datetime | None = None) -> str | None:
  """A buyer's personnummer as 12 digits, or None when it is missing or invalid."""
  digits = expand_personnummer_to_12(value, now) if value else None
  return digits if digits and validate_personnummer(digits)["valid"] else None


def _property_fields(property_: Mapping[str, Any] | None) -> _Property | None:
  designation = js_trim((property_ or {}).get("designation") or "")
  if not property_ or not designation:
    return None
  if property_.get("type") != "apartment":
    return _Property(housing_designation=designation)
  brf = js_trim(property_.get("brfOrgNumber") or "")
  return _Property(apartment_number=designation, brf_org_number=brf) if _BRF_ORG_NUMBER.fullmatch(brf) else None


def spread_deduction(total: Decimal, bases: Sequence[Decimal]) -> list[Decimal]:
  """The deduction over the work rows in proportion to each row's price including moms; the öre the rounding leaves go on the
  (first) largest row."""
  # In doubles, summed left to right, as the TS did: a half öre rounds the way it did there.
  weights = [to_double(base) for base in bases]
  whole = reduce(add, weights, 0.0)
  if whole <= 0:
    return [Decimal(0) for _ in bases]
  shares = [round_ore(to_double(total) * weight / whole) for weight in weights]
  residual = round_ore(total - sum(shares, Decimal(0)))
  if residual:
    largest = max(range(len(bases)), key=lambda index: bases[index])
    shares[largest] = round_ore(shares[largest] + residual)
  return shares


def _hours_of(item: PlanItem, provider_hours: Any) -> Decimal | None:
  if provider_hours is not None and provider_hours > 0:
    return from_double(to_double(provider_hours))
  if item.unit and _HOUR_UNITS.fullmatch(js_trim(item.unit)) and item.quantity is not None and item.quantity > 0:
    return item.quantity
  return None


def _amounts_differ(a: Any, b: Any) -> bool:
  """`Math.abs(roundOre(a) - roundOre(b)) >= 0.01`, in doubles as the TS compared them."""
  return abs(to_double(round_ore(a)) - to_double(round_ore(b))) >= 0.01


def plan_migrated_deduction(invoice: PlanInvoice, dto: Mapping[str, Any], *, today: str, now: datetime | None = None) -> MigratedDeductionPlan:
  """`dto`: the provider's invoice detail, a SalesInvoiceDto under its TS keys. `today`: YYYY-MM-DD; `now` infers the century of
  a 10-digit personnummer."""
  deduction: Mapping[str, Any] | None = dto.get("householdDeduction")

  # Already carries a deduction: the step ran (or the invoice was given one here). The only question left is whether the
  # provider has since sent it to Skatteverket too.
  if (invoice.deduction_total or 0) > 0 or any(item.deduction_type for item in invoice.items):
    if invoice.reclassification_voucher_id and deduction and deduction.get("providerState") == "requested":
      return DoubleRequestPlan(invoice.id, round_ore(invoice.deduction_total or 0))
    return SkipPlan(invoice.id, "already_applied")

  plan = _plan_open(invoice, dto, deduction, today, now)
  # A voucher posted by a run that stopped before the write: anything but completing it leaves 1513 holding a claim the
  # invoice does not show.
  if invoice.reclassification_voucher_id and not isinstance(plan, ApplyPlan):
    return ReviewPlan(
      invoice.id,
      "voucher_without_deduction",
      deduction_type=deduction["kind"] if deduction else None,
      deduction_total=round_ore(deduction["amount"]) if deduction else None,
    )
  return plan


def _plan_open(invoice: PlanInvoice, dto: Mapping[str, Any], deduction: Mapping[str, Any] | None, today: str, now: datetime | None) -> MigratedDeductionPlan:
  expected = _expected_of(invoice)
  total, paid = expected.total, expected.paid_amount
  if not is_owed_invoice_status(invoice.status) or total <= 0:
    return SkipPlan(invoice.id, "not_open")

  skip: MigratedDeductionSkipReason | None = None
  if not deduction or not deduction["amount"] > 0:
    skip = "no_deduction"
  elif deduction.get("providerState") == "requested":
    skip = "requested_at_provider"
  elif deduction.get("providerState") == "rejected":
    skip = "rejected_at_provider"
  if skip or not deduction:
    part_paid = invoice.status in ("sent", "overdue") and 0 < paid < total
    return StatusOnlyPlan(invoice.id, expected) if part_paid else SkipPlan(invoice.id, skip or "no_deduction")

  deduction_total = round_ore(deduction["amount"])
  review = ReviewPlan(invoice.id, "personnummer", deduction_type=deduction["kind"], deduction_total=deduction_total)

  if (invoice.currency or "SEK").upper() != "SEK":
    return replace(review, reason="not_sek")
  # One buyer per invoice: the invoice holds one personnummer.
  buyers = deduction["buyers"]
  if len(buyers) > 1:
    return replace(review, reason="several_buyers")
  personnummer = normalize_buyer_personnummer(buyers[0].get("personnummer") if buyers else None, now)
  if not personnummer:
    return review

  items = _plan_items(invoice, dto["lines"], deduction, deduction_total, round_ore(total - paid))
  if isinstance(items, str):
    return replace(review, reason=items)

  plan = ApplyPlan(
    invoice_id=invoice.id,
    deduction_type=deduction["kind"],
    deduction_total=deduction_total,
    personnummer=personnummer,
    paid_on=None,
    resulting_status=invoice.status,
    expected=expected,
    items=items,
    reuse_voucher_id=invoice.reclassification_voucher_id,
  )
  if paid == 0:
    return plan
  if paid < round_ore(total - deduction_total):
    return replace(plan, resulting_status="partially_paid")

  # The buyer has paid their whole share. The begäran reports the day that payment arrived, which only the provider knows; it
  # is trusted only when the provider's open amount is exactly ours, i.e. no payment was registered on either side since the
  # migration.
  payment = dto["paymentStatus"]
  if _amounts_differ(payment["balance"]["value"], total - paid):
    return replace(review, reason="provider_remaining_differs")
  stated = _DATE.match(payment.get("lastPaymentDate") or "")
  if not stated or stated[0] > today:
    return replace(review, reason="payment_date_missing")
  if is_past_request_deadline(stated[0], today):
    return replace(review, reason="past_deadline", paid_on=stated[0])
  return replace(plan, paid_on=stated[0], resulting_status="paid")


def _plan_items(
  invoice: PlanInvoice, rows: Sequence[Mapping[str, Any]], deduction: Mapping[str, Any], deduction_total: Decimal, remaining: Decimal
) -> tuple[PlannedItemDeduction, ...] | MigratedDeductionReviewReason:
  """The deduction on each work row, or why the invoice needs a person."""
  # The provider's rows must be the rows stored here, one for one.
  if len(rows) != len(invoice.items):
    return "rows_differ"
  if any(_amounts_differ(row["lineExtensionAmount"]["value"], item.line_total) for row, item in zip(rows, invoice.items, strict=True)):
    return "rows_differ"
  work_rows = [(item, row["householdWork"]) for row, item in zip(rows, invoice.items, strict=True) if row.get("householdWork") and item.line_type != "text"]
  if not work_rows:
    return "rows_differ"
  if any(work.get("workType") is None for _, work in work_rows):
    return "unmapped_work_type"

  if deduction_total != deduction_total.to_integral_value():
    return "deduction_not_whole_kronor"
  if deduction_total > remaining:
    return "deduction_exceeds_remaining"
  bases = [round_ore(item.line_total + item.vat_amount) for item, _ in work_rows]
  if deduction_total > sum(bases, Decimal(0)):
    return "rows_differ"

  property_ = _property_fields(deduction.get("property"))
  if deduction["kind"] != "rut" and not property_:
    return "missing_property"
  property_ = property_ or _Property()

  items = tuple(
    PlannedItemDeduction(
      id=item.id,
      line_total=round_ore(item.line_total),
      vat_amount=round_ore(item.vat_amount),
      deduction_amount=share,
      labor_hours=_hours_of(item, work.get("hours")),
      work_type=work["workType"],
      housing_designation=property_.housing_designation,
      apartment_number=property_.apartment_number,
      brf_org_number=property_.brf_org_number,
    )
    for (item, work), share in zip(work_rows, spread_deduction(deduction_total, bases), strict=True)
  )

  # The same per-row bar an invoice issued here must clear.
  issues = deduction_line_issues([{"deduction_type": deduction["kind"], "work_type": i.work_type, "labor_hours": i.labor_hours} for i in items])
  if issues:
    return _LINE_ISSUE_REASON[issues[0].code]
  if any(item.labor_hours is not None and item.labor_hours > _MAX_LABOR_HOURS for item in items):
    return "missing_hours"
  return items
