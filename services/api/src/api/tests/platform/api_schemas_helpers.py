"""Shared fixtures of src/lib/api/__tests__/schemas.test.ts: minimal valid objects and safeParse helpers."""

from typing import Any

from api.common.zod import SafeParseResult, ZodIssue, safe_parse, zod_output
from api.tests.port_manifest import behind_pin

VALID_UUID = "550e8400-e29b-41d4-a716-446655440000"

# schemas.test.ts cases of the f55bc8614 pin whose rules lib/api/schemas.ts gains at that pin: behind_pin until
# platform.delta.03 brings api.common.api_schemas there.
SCHEMAS_AT_PIN = behind_pin("files", "src/lib/api/schemas.ts", "schemas.test.ts at the f55bc8614 pin")

# lib/reconciliation/limits.ts: Math.floor((MAX_ROWS_PER_REQUEST - 1) / 2), MAX_ROWS_PER_REQUEST being 1000.
MAX_BANK_ROW_SPLIT = 499


def ok(schema: Any, raw: Any) -> bool:
  return safe_parse(schema, raw).success


def parse(schema: Any, raw: Any) -> SafeParseResult[Any]:
  return safe_parse(schema, raw)


def data(schema: Any, raw: Any) -> Any:
  """result.data as Zod returns it (absent keys absent)."""
  result = safe_parse(schema, raw)
  assert result.success, result.error and result.error.issues
  return zod_output(result.data)


def issues(schema: Any, raw: Any) -> list[ZodIssue]:
  result = safe_parse(schema, raw)
  assert not result.success, "expected a validation failure"
  assert result.error is not None
  return result.error.issues


def paths(schema: Any, raw: Any) -> list[str]:
  result = safe_parse(schema, raw)
  if result.success or result.error is None:
    return []
  return [".".join(str(p) for p in i.path) for i in result.error.issues]


def find(issue_list: list[ZodIssue], *, path_has: str | None = None, path: str | None = None, message: str | None = None) -> ZodIssue | None:
  for issue in issue_list:
    if path_has is not None and path_has not in issue.path:
      continue
    if path is not None and ".".join(str(p) for p in issue.path) != path:
      continue
    if message is not None and issue.message != message:
      continue
    return issue
  return None


def invoice_item(**overrides: Any) -> dict[str, Any]:
  return {"description": "Consulting", "quantity": 10, "unit": "tim", "unit_price": 1000, **overrides}


def invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "customer_id": VALID_UUID,
    "invoice_date": "2025-03-15",
    "due_date": "2025-04-14",
    "currency": "SEK",
    "items": [invoice_item()],
    **overrides,
  }


def customer(**overrides: Any) -> dict[str, Any]:
  return {"name": "Acme AB", "customer_type": "swedish_business", **overrides}


def supplier(**overrides: Any) -> dict[str, Any]:
  return {"name": "Leverantör AB", "supplier_type": "swedish_business", **overrides}


def supplier_invoice_item(**overrides: Any) -> dict[str, Any]:
  return {"description": "Material", "amount": 5000, "account_number": "4010", **overrides}


def supplier_invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "supplier_id": VALID_UUID,
    "supplier_invoice_number": "F-2025-001",
    "invoice_date": "2025-03-01",
    "due_date": "2025-03-31",
    "items": [supplier_invoice_item()],
    **overrides,
  }


def journal_entry_line(**overrides: Any) -> dict[str, Any]:
  return {"account_number": "1930", "debit_amount": 1000, "credit_amount": 0, **overrides}


def journal_entry(**overrides: Any) -> dict[str, Any]:
  return {
    "fiscal_period_id": VALID_UUID,
    "entry_date": "2025-03-15",
    "description": "Bank deposit",
    "lines": [
      journal_entry_line(account_number="1930", debit_amount=1000, credit_amount=0),
      journal_entry_line(account_number="3001", debit_amount=0, credit_amount=1000),
    ],
    **overrides,
  }
