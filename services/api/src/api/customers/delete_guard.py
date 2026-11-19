"""Whether a customer may be hard-deleted (port of src/lib/customers/delete-guard.ts, crm#263).

invoices, sales_orders, projects and deadlines reference customers ON DELETE SET NULL, so the database lets a customer
go and strips it from everything that pointed at it. For invoices that loses the buyer: an invoice row stores no copy
of the customer's name or address (ML 17 kap 24 §, BFL 7 kap 2 §). So a customer that any invoice row (drafts
included), sales order or recurring invoice points at is not deleted. Projects and deadlines keep SET NULL on purpose.

Checked in the application before the delete, which leaves a window of milliseconds in which a concurrent insert can
still be orphaned. Recurring schedules are ON DELETE RESTRICT already; they are counted so the refusal can say what to
remove instead of surfacing a bare 23503.
"""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt

type CustomerDeleteBlockCode = Literal[
  # A numbered or non-draft invoice row: kept, so the customer is kept.
  "CUSTOMER_HAS_ISSUED_INVOICES",
  # Only unnumbered drafts: deleting them first frees the customer.
  "CUSTOMER_HAS_DRAFT_INVOICES",
  "CUSTOMER_HAS_SALES_ORDERS",
  "CUSTOMER_HAS_RECURRING_INVOICES",
]


@dataclass(frozen=True, slots=True)
class CustomerDependents:
  # Invoice rows that stay for good: anything that left draft, plus numbered drafts (makulerade, not deleted).
  issued_invoices: int
  # Unnumbered drafts: the only invoice rows a delete removes.
  draft_invoices: int
  sales_orders: int
  recurring_invoice_schedules: int

  def to_dict(self) -> dict[str, int]:
    return {
      "issued_invoices": self.issued_invoices,
      "draft_invoices": self.draft_invoices,
      "sales_orders": self.sales_orders,
      "recurring_invoice_schedules": self.recurring_invoice_schedules,
    }


@dataclass(frozen=True, slots=True)
class CustomerDeleteCheck:
  deletable: bool
  dependents: CustomerDependents
  code: CustomerDeleteBlockCode | None = None

  def to_dict(self) -> dict[str, object]:
    out: dict[str, object] = {"deletable": self.deletable}
    if self.code is not None:
      out["code"] = self.code
    out["dependents"] = self.dependents.to_dict()
    return out


def customer_delete_blocker(dependents: CustomerDependents) -> CustomerDeleteBlockCode | None:
  """The refusal for a set of dependents, or None when nothing points at the customer. The permanent reason comes
  first: telling someone to delete their drafts is pointless when an issued invoice keeps the customer anyway."""
  if dependents.issued_invoices > 0:
    return "CUSTOMER_HAS_ISSUED_INVOICES"
  if dependents.draft_invoices > 0:
    return "CUSTOMER_HAS_DRAFT_INVOICES"
  if dependents.sales_orders > 0:
    return "CUSTOMER_HAS_SALES_ORDERS"
  if dependents.recurring_invoice_schedules > 0:
    return "CUSTOMER_HAS_RECURRING_INVOICES"
  return None


_COUNTS = {
  # .or('status.neq.draft,invoice_number.not.is.null'): left draft, or numbered.
  "issued": "SELECT count(*) AS n FROM invoices WHERE company_id = :c AND customer_id = :id AND (status <> 'draft' OR invoice_number IS NOT NULL)",
  "drafts": "SELECT count(*) AS n FROM invoices WHERE company_id = :c AND customer_id = :id AND status = 'draft' AND invoice_number IS NULL",
  "orders": "SELECT count(*) AS n FROM sales_orders WHERE company_id = :c AND customer_id = :id",
  "schedules": "SELECT count(*) AS n FROM recurring_invoice_schedules WHERE company_id = :c AND customer_id = :id",
}


async def check_customer_deletable(session: AsyncSession, company_id: UUID | str, customer_id: UUID | str) -> CustomerDeleteCheck:
  """Counts what points at the customer and says whether it may be deleted. Raises the database error when a count
  fails: refusing to judge is safer than deleting on a guess."""
  params = {"c": str(company_id), "id": str(customer_id)}
  counts: dict[str, int] = {}
  for key, sql in _COUNTS.items():
    # The id is bound as text and cast by Postgres, so a malformed id is a refused count, as PostgREST answered it.
    result = await attempt(session, sql.replace(":id", "CAST(:id AS text)::uuid"), params)
    if result.error is not None:
      raise result.error
    counts[key] = int(result.rows[0]["n"])

  dependents = CustomerDependents(
    issued_invoices=counts["issued"],
    draft_invoices=counts["drafts"],
    sales_orders=counts["orders"],
    recurring_invoice_schedules=counts["schedules"],
  )
  code = customer_delete_blocker(dependents)
  return CustomerDeleteCheck(deletable=False, code=code, dependents=dependents) if code else CustomerDeleteCheck(deletable=True, dependents=dependents)
