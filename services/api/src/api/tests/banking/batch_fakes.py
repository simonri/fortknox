"""TS-behaviour fakes for the owner stubs the batch routes reach (suggest-categories, bulk-book, match-batch), installed
while the stubs still raise PortStub (fake_if_stubbed), so the cases run the real port once the owner lands. Each is
the TS function translated line for line.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import pytest
from api.agent import service as agent_service
from api.audit import processing_history
from api.audit.processing_history import AppendEventInput
from api.invoices import service as invoices_service
from api.common.zod import compile_js_regex
from api.money import js_math_round
from api.tax import service as tax_service
from api.tests.ledger.owner_fakes import fake_if_stubbed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# ── agent: src/lib/agent/categorize/read.ts ──


async def load_reads(session: AsyncSession, company_id: Any, transaction_ids: list[str]) -> dict[str, dict[str, Any]]:
  out: dict[str, dict[str, Any]] = {}
  if not transaction_ids:
    return out
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text("""
              SELECT transaction_id, underlag_key, has_underlag, account, category, vat_treatment, reverse_charge, confidence, model_confidence,
                     agreement, from_candidate, reasoning, candidates, model, updated_at
              FROM transaction_assistant_reads WHERE company_id = :c AND transaction_id = ANY(CAST(:ids AS uuid[]))
            """),
            {"c": company_id, "ids": transaction_ids},
          )
        )
        .mappings()
        .all()
      )
  except Exception:
    return out
  for row in rows:
    read = dict(row)
    read["transaction_id"] = str(read["transaction_id"])
    out[read["transaction_id"]] = {**read, "confidence": float(read["confidence"]), "candidates": read["candidates"] or []}
  return out


def read_is_fresh(read: Mapping[str, Any], tx: Mapping[str, Any]) -> bool:  # read-shape.ts
  return read.get("underlag_key") == tx.get("document_id")


# ── invoicing: src/lib/invoices/already-explained-guard.ts ──


def bind_explained_override(explaining_set: Mapping[str, Any] | None, override: Mapping[str, Any]) -> dict[str, Any]:
  if not explaining_set:
    return {"status": "clear"}
  detected = sorted(v["journal_entry_id"] for v in explaining_set["vouchers"])
  expected = sorted(override.get("expected_journal_entry_ids") or [])
  bound = override.get("force") is True and len(detected) == len(expected) and all(a == b for a, b in zip(detected, expected, strict=True))
  if not bound:
    return {"status": "blocked", "set": explaining_set, "force_rejected": override.get("force") is True}
  return {"status": "overridden", "set": explaining_set}


async def guard_already_explained(
  session: AsyncSession, company_id: Any, transaction: Any, override: Mapping[str, Any], options: Mapping[str, Any] | None = None
) -> dict[str, Any]:
  explaining_set = None
  try:
    explaining_set = await invoices_service.detect_explaining_voucher_set_for_transaction(session, company_id, transaction)
  except Exception as err:
    if options and options.get("onDetectError"):
      options["onDetectError"](err)
    if override.get("force") is True:
      return {"status": "unverifiable", "error": err}
  return bind_explained_override(explaining_set, override)


def already_explained_details(outcome: Mapping[str, Any]) -> dict[str, Any]:
  return {
    "vouchers": outcome["set"]["vouchers"],
    "total": outcome["set"]["total"],
    "bank_account_number": outcome["set"]["bank_account_number"],
    "same_date": outcome["set"]["same_date"],
    "force_rejected": outcome["force_rejected"],
  }


async def record_explained_override(
  session: AsyncSession, company_id: Any, transaction_id: str, explaining_set: Mapping[str, Any], audit: Mapping[str, Any], on_error: Any = None
) -> None:
  try:
    await processing_history.append_processing_history_with_session(
      session,
      AppendEventInput(
        company_id=company_id,
        correlation_id=transaction_id,
        aggregate_type="BankTransaction",
        aggregate_id=transaction_id,
        event_type="BankTransactionDuplicateDismissed",
        payload={
          "transaction_id": transaction_id,
          "dismissed_journal_entry_ids": [v["journal_entry_id"] for v in explaining_set["vouchers"]],
          "dismissed_voucher_labels": [v["voucher_label"] for v in explaining_set["vouchers"]],
          "total_ore": int(js_math_round(float(explaining_set["total"]) * 100)),
          "bank_account_number": explaining_set["bank_account_number"],
          "same_date": explaining_set["same_date"],
          "via": audit["via"],
        },
        actor=audit["actor"],
        occurred_at=datetime.now(UTC),
      ),
    )
  except Exception as err:
    if on_error:
      on_error(err)


# ── invoicing: src/lib/invoices/clear-settled-batch-allocations.ts ──


async def clear_settled_batch_allocation_suggestions(session: AsyncSession, company_id: Any, allocations: list[Mapping[str, Any]], transaction_id: str) -> None:
  for alloc in allocations:
    if alloc.get("status") != "paid":
      continue
    if alloc.get("kind") == "customer_invoice" and alloc.get("invoice_id"):
      await invoices_service.clear_settled_invoice_suggestions(session, company_id, "invoice", alloc["invoice_id"], {"exceptTransactionId": transaction_id})
    elif alloc.get("kind") == "supplier_invoice" and alloc.get("supplier_invoice_id"):
      await invoices_service.clear_settled_invoice_suggestions(
        session, company_id, "supplier_invoice", alloc["supplier_invoice_id"], {"exceptTransactionId": transaction_id}
      )


# ── tax: src/lib/tax/expense-warnings.ts suggestCategory ──

_CATEGORY_PATTERNS = [
  (compile_js_regex(pattern, ignore_case=True), category)
  for pattern, category in (
    ("spotify|netflix|adobe|software|app store", "expense_software"),
    ("kamera|camera|ljud|mikrofon|ring light|studio", "expense_equipment"),
    ("flyg|tåg|hotel|taxi|uber", "expense_travel"),
    ("facebook ads|google ads|instagram|marknadsföring|marketing", "expense_marketing"),
    ("revisor|advokat|konsult|accountant|lawyer", "expense_professional_services"),
    ("kurs|utbildning|course|workshop", "expense_education"),
    ("kontor|office|skriv|hyra", "expense_office"),
    ("bankavgift|bankfee|monthly fee|kontoavgift|serviceavgift", "expense_bank_fees"),
    ("kortavgift|card fee|annual fee", "expense_card_fees"),
    ("valutaväxling|currency|exchange|FX fee", "expense_currency_exchange"),
  )
]


def suggest_category(description: str) -> str | None:
  for pattern, category in _CATEGORY_PATTERNS:
    if pattern.search(description):
      return category
  return None


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, tax_service, "suggest_category", suggest_category)
  fake_if_stubbed(monkeypatch, agent_service, "load_reads", load_reads)
  fake_if_stubbed(monkeypatch, agent_service, "read_is_fresh", read_is_fresh)
  fake_if_stubbed(monkeypatch, invoices_service, "guard_already_explained", guard_already_explained)
  fake_if_stubbed(monkeypatch, invoices_service, "already_explained_details", already_explained_details)
  fake_if_stubbed(monkeypatch, invoices_service, "record_explained_override", record_explained_override)
  fake_if_stubbed(monkeypatch, invoices_service, "clear_settled_batch_allocation_suggestions", clear_settled_batch_allocation_suggestions)
