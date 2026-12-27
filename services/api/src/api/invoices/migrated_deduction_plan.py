"""What the post-migration deduction step does with one imported invoice (src/lib/invoices/migrated-deduction-plan.ts).

The plan types only, which api.invoices.migrated_deduction_apply reads; the planner itself is invoicing.api.25's.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal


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
  deduction_type: Literal["rot", "rut", "gron_teknik"]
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
