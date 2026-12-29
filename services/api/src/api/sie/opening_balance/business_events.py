"""The posting port's events for opening balances and SIE imports (port of src/lib/import/import-business-events.ts). No
category, party, amount or mapping version: an IB is a set of balances a person typed or a file stated."""

from typing import Any

from api.bookkeeping.link_stamp import LinkBasisColumns


def _year_event(kind: str, fiscal_period_id: str, occurred_on: str, link_basis: LinkBasisColumns) -> dict[str, Any]:
  evidence = link_basis["link_evidence"]
  return {
    "kind": kind,
    "occurredOn": occurred_on,
    "subject": {"type": "fiscal_period", "id": fiscal_period_id},
    "evidence": {"link_basis": link_basis["link_basis"], **({"link_evidence": evidence} if evidence is not None else {})},
    "pendingOperationId": (evidence or {}).get("pending_operation_id"),
    "jurisdiction": "SE",
  }


def opening_balance_business_event(fiscal_period_id: str, period_start: str, link_basis: LinkBasisColumns) -> dict[str, Any]:
  """openingBalanceBusinessEvent: a year's IB verifikat, set or corrected, dated the year's first day."""
  return _year_event("ledger.opening_balance", fiscal_period_id, period_start, link_basis)


def opening_balance_storno_business_event(fiscal_period_id: str, occurred_on: str, link_basis: LinkBasisColumns) -> dict[str, Any]:
  """openingBalanceStornoBusinessEvent: the storno of the IB a correction replaces (user_created), or of the corrected one
  when the correction could not be finished (system_derived), dated the day it is made."""
  return _year_event("ledger.storno", fiscal_period_id, occurred_on, link_basis)


def sie_import_business_event(import_id: str, file_hash: str, voucher_count: int, completed_on: str) -> dict[str, Any]:
  """sieImportBusinessEvent: a finished import job, one event for all its verifikat and one per job however often the
  completion is retried."""
  return {
    "kind": "ledger.history_import",
    "occurredOn": completed_on,
    "subject": {"type": "sie_import", "id": import_id},
    "evidence": {"link_basis": "import_carried_over", "file_hash": file_hash, "voucher_count": voucher_count},
    "jurisdiction": "SE",
    "idempotencyKey": f"ledger.history_import:sie_import:{import_id}",
  }
