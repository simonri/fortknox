"""The other modules' functions the ported engine calls, faked with their TS bodies while they are still PortStubs
(ledger's dimension resolver/rules and account backfill, banking's release_reversed_entry_transactions, invoicing's
customer share and ROT/RUT reclaim reversal). `fake_while_stubbed` swaps a fake in only while the owner's stub raises,
so these tests run the real code once the owners land.
"""

import re
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.accounts import account_backfill
from api.dimensions import service as dimensions
from api.invoices import service as invoicing
from api.money import js_round2
from api.tests.tenancy.conftest import fake_while_stubbed
from api.transactions import service as banking
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# dimension-rule-policy.ts: the sources exempt from account dimension rules / registry validation.
_RULE_EXEMPT = {k for k, v in dimensions.DIMENSION_RULE_POLICY.items() if v == "exempt"}
_VALIDATION_EXEMPT = {"accrual"}


def normalize_line_dimensions(line: Any) -> dict[str, str]:
  """dimension-resolver.ts normalizeLineDimensions."""
  out: dict[str, str] = {}
  cost_center = (line.get("cost_center") or "").strip()
  if cost_center:
    out["1"] = cost_center
  project = (line.get("project") or "").strip()
  if project:
    out["6"] = project
  for key, value in (line.get("dimensions") or {}).items():
    if not re.fullmatch(r"\d+", key) or int(key) < 1:
      continue
    dim_no = str(int(key))
    trimmed = value.strip() if isinstance(value, str) else ""
    if not trimmed:
      out.pop(dim_no, None)
      continue
    out[dim_no] = trimmed
  return out


def coerce_dimensions_bag(raw: Any) -> dict[str, str] | None:
  if raw is None or not isinstance(raw, dict):
    return None
  dims = normalize_line_dimensions({"dimensions": raw})
  return dims or None


async def validate_entry_dimensions(session: Any, company_id: Any, lines: list[Any]) -> None:
  return None


async def fetch_active_dimension_rules(session: Any, company_id: Any) -> list[dict[str, Any]]:
  return []


def apply_dimension_rules(lines: list[Any], rules: list[dict[str, Any]]) -> list[Any]:
  return lines


async def backfill_standard_bas_accounts(session: Any, company_id: Any, user_id: Any, account_numbers: list[str]) -> list[str]:
  return []


async def release_reversed_entry_transactions(session: AsyncSession, company_id: Any, entry_id: Any) -> dict[str, int]:
  """The RPC's pointer release (no junction drop needed by these tests)."""
  result = await session.execute(
    text("""
      UPDATE transactions SET journal_entry_id = NULL, is_business = NULL, category = NULL, reconciliation_method = NULL
       WHERE company_id = :c AND journal_entry_id = CAST(:id AS uuid)
    """),
    {"c": str(company_id), "id": str(entry_id)},
  )
  return {"released": result.rowcount, "dropped": 0}


def invoice_customer_outstanding(invoice: Any, paid: Any) -> Decimal:
  """customer-share.ts: total less the unreclaimed ROT/RUT deduction, less paid."""
  share = Decimal(str(invoice["total"])) - (Decimal(str(invoice["deduction_total"] or 0)) - Decimal(str(invoice["deduction_reclaimed_total"] or 0)))
  return js_round2(share - Decimal(str(paid)))


async def sync_rot_rut_reclaim_after_reversal(session: Any, company_id: Any, entry_id: Any) -> None:
  return None


def fake_engine_owner_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_while_stubbed(monkeypatch, dimensions, "normalize_line_dimensions", normalize_line_dimensions, {})
  fake_while_stubbed(monkeypatch, dimensions, "coerce_dimensions_bag", coerce_dimensions_bag, None)
  fake_while_stubbed(monkeypatch, dimensions, "is_dimension_rule_exempt_source", lambda s: s in _RULE_EXEMPT, "manual")
  fake_while_stubbed(monkeypatch, dimensions, "is_dimension_validation_exempt_source", lambda s: s in _VALIDATION_EXEMPT, "manual")
  fake_while_stubbed(monkeypatch, dimensions, "apply_dimension_rules", apply_dimension_rules, [], [])
  fake_while_stubbed(
    monkeypatch, invoicing, "invoice_customer_outstanding", invoice_customer_outstanding, {"total": 0, "deduction_total": 0, "deduction_reclaimed_total": 0}, 0
  )
  # The async ones raise PortStub only when awaited: replaced outright while they are stubs (probed by source).
  for module, name, fake in (
    (dimensions, "validate_entry_dimensions", validate_entry_dimensions),
    (dimensions, "fetch_active_dimension_rules", fetch_active_dimension_rules),
    (account_backfill, "backfill_standard_bas_accounts", backfill_standard_bas_accounts),
    (banking, "release_reversed_entry_transactions", release_reversed_entry_transactions),
    (invoicing, "sync_rot_rut_reclaim_after_reversal", sync_rot_rut_reclaim_after_reversal),
  ):
    if _is_stub(getattr(module, name)):
      monkeypatch.setattr(module, name, fake)


def _is_stub(fn: Any) -> bool:
  import inspect

  return "raise PortStub(" in inspect.getsource(fn)


ACCOUNT_TYPES = {"1": ("asset", "debit"), "2": ("liability", "credit"), "3": ("revenue", "credit")}


async def insert_accounts(session: AsyncSession, company_id: UUID, user_id: UUID, *numbers: str, inactive: tuple[str, ...] = ()) -> None:
  """Chart rows for the given BAS numbers (classes 4-8 as expenses)."""
  for number in numbers:
    account_type, normal = ACCOUNT_TYPES.get(number[0], ("expense", "debit"))
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
        VALUES (:u, :c, :n, :name, :cls, :type, :normal, :active)
      """),
      {
        "u": user_id,
        "c": company_id,
        "n": number,
        "name": f"Konto {number}",
        "cls": int(number[0]),
        "type": account_type,
        "normal": normal,
        "active": number not in inactive,
      },
    )
