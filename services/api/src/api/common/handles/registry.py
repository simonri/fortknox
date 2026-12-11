"""The typed-handle registry, port of src/lib/handles/registry.ts: one row per record type a handle can name.

A handle is `<prefix>_<the UUID as 32 lowercase hex>` (`je_0e9c...`). The prefixes are a public contract: agents
store handles for years, so a row is only ever appended, never renamed, reused or dropped. `segments` are the v1 path
collections whose parameter takes the type; `fields` the request field bases (`<base>_id`, `<base>_ids`) that do.
"""

from dataclasses import dataclass
from typing import Literal, TypeGuard, cast


@dataclass(frozen=True, slots=True)
class HandleResource:
  type: str
  prefix: str
  label: str
  segments: tuple[str, ...]
  fields: tuple[str, ...]


HANDLE_RESOURCES: tuple[HandleResource, ...] = (
  HandleResource("company", "cmp", "company", ("companies",), ("company",)),
  HandleResource("journal_entry", "je", "journal entry", ("journal-entries",), ("journal_entry",)),
  HandleResource("invoice", "inv", "customer invoice", ("invoices",), ("invoice",)),
  HandleResource("supplier_invoice", "sinv", "supplier invoice", ("supplier-invoices",), ("supplier_invoice",)),
  HandleResource("customer", "cus", "customer", ("customers",), ("customer",)),
  HandleResource("supplier", "sup", "supplier", ("suppliers",), ("supplier",)),
  HandleResource("transaction", "txn", "bank transaction", ("transactions",), ("transaction",)),
  HandleResource("document", "doc", "document", ("documents", "underlag"), ("document",)),
  HandleResource("pending_operation", "pop", "pending operation", ("pending-operations",), ("pending_operation",)),
  HandleResource("fiscal_period", "fp", "fiscal period", ("fiscal-periods",), ("fiscal_period", "period")),
  HandleResource("accrual_schedule", "acs", "accrual schedule", ("accrual-schedules",), ("accrual_schedule",)),
  HandleResource("employee", "emp", "employee", ("employees", "payslips"), ("employee",)),
  HandleResource("salary_run", "srun", "salary run", ("salary-runs",), ("salary_run",)),
  HandleResource("article", "art", "article", ("articles",), ("article",)),
  HandleResource("asset", "ast", "fixed asset", ("assets",), ("asset",)),
  HandleResource("dimension", "dim", "dimension", ("dimensions",), ("dimension",)),
  HandleResource("dimension_value", "dimv", "dimension value", ("values",), ("dimension_value",)),
  HandleResource("inbox_item", "inbx", "inbox item", ("inbox-items",), ("inbox_item",)),
  HandleResource("expense_claim", "exp", "expense claim", ("expense-claims",), ("expense_claim",)),
  HandleResource("cash_account", "cash", "cash account", ("cash-accounts",), ("cash_account",)),
  HandleResource("payment_order", "pmt", "payment order", ("payment-orders",), ("payment_order",)),
  HandleResource("supplier_payment_batch", "spb", "supplier payment batch", ("supplier-payment-batches",), ("supplier_payment_batch",)),
  HandleResource("webhook", "wh", "webhook", ("webhooks",), ("webhook",)),
  HandleResource("webhook_delivery", "whd", "webhook delivery", ("webhook-deliveries",), ("webhook_delivery",)),
  HandleResource("operation", "op", "async operation", ("operations",), ()),
  HandleResource("service_account", "svc", "service account", ("service-accounts",), ("service_account",)),
  HandleResource("api_key", "key", "API key", ("keys",), ("api_key",)),
  # A row of the trigger-written audit log (GET /audit-trail).
  HandleResource("audit_log_entry", "aud", "audit log entry", (), ("audit_log_entry",)),
  # An "avstämt t.o.m." sign-off on a reconcilable account. A bare `signoff_id` stays untyped: the name alone does
  # not say which sign-off.
  HandleResource("reconciliation_signoff", "rso", "reconciliation sign-off", ("signoff",), ("reconciliation_signoff",)),
  HandleResource("voucher_gap_explanation", "vgap", "voucher gap explanation", (), ("voucher_gap_explanation",)),
  HandleResource("team", "team", "team", (), ("team",)),
  # What a posting meant in business terms (business_events). No v1 route reads one yet; the field base types
  # business_event_id.
  HandleResource("business_event", "bev", "business event", (), ("business_event",)),
  # An SIE import job (a sie_imports row), the subject of its ledger.history_import business event. Types no v1 path
  # or field yet: the import routes keep their plain UUIDs.
  HandleResource("sie_import", "sie", "SIE import", (), ()),
)

HandleType = Literal[
  "company",
  "journal_entry",
  "invoice",
  "supplier_invoice",
  "customer",
  "supplier",
  "transaction",
  "document",
  "pending_operation",
  "fiscal_period",
  "accrual_schedule",
  "employee",
  "salary_run",
  "article",
  "asset",
  "dimension",
  "dimension_value",
  "inbox_item",
  "expense_claim",
  "cash_account",
  "payment_order",
  "supplier_payment_batch",
  "webhook",
  "webhook_delivery",
  "operation",
  "service_account",
  "api_key",
  "audit_log_entry",
  "reconciliation_signoff",
  "voucher_gap_explanation",
  "team",
  "business_event",
  "sie_import",
]

_BY_TYPE = {r.type: r for r in HANDLE_RESOURCES}
_BY_PREFIX = {r.prefix: r for r in HANDLE_RESOURCES}
_BY_SEGMENT = {s: r for r in HANDLE_RESOURCES for s in r.segments}


def handle_resource(type_: HandleType) -> HandleResource:
  """The registry row of a type: every HandleType is a row by construction."""
  return _BY_TYPE[type_]


def resource_for_prefix(prefix: str) -> HandleResource | None:
  return _BY_PREFIX.get(prefix)


def type_for_path_segment(segment: str | None) -> HandleType | None:
  """The type a v1 path parameter takes, by the collection segment before it; None for a segment no type claims."""
  if segment is None:
    return None
  resource = _BY_SEGMENT.get(segment)
  return cast(HandleType, resource.type) if resource is not None else None


def is_handle_type(value: object) -> TypeGuard[HandleType]:
  return isinstance(value, str) and value in _BY_TYPE
