"""Already-explained guards for booking a bank row against invoices (src/lib/invoices/already-explained-guard.ts,
invoicing.api.02).

A bank feed can deliver several affärshändelser as ONE row, and each may already be booked on its own via "Markera
som betald". The detectors live in duplicate-payment-detection (api.invoices.service, its own chunk); this module is
the one place that turns a detector's answer into a decision, so every door that books a bank row refuses, overrides
and records in exactly the same way (issue #2294).

Override binding: force=true is honoured only when the caller echoes the exact set (or candidate) detected NOW.
Detection failures fail OPEN without force (the booking RPCs remain the atomicity boundary); callers log the miss
through `onDetectError`.

The outcomes are the TS's tagged unions as dicts; sets and candidates are the detector's dicts.
"""

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.audit import processing_history
from api.audit.processing_history import AppendEventInput
from api.common.format import format_amount
from api.money import js_math_round, to_double

type Outcome = dict[str, Any]


# ── 1:N: the explaining voucher set (match_batch_allocate) ──


def bind_explained_override(explaining_set: Mapping[str, Any] | None, override: Mapping[str, Any]) -> Outcome:
  """Pure binding check. Order of the expected ids does not matter; the count and every id must match, so a subset
  or a superset of the set is refused."""
  if not explaining_set:
    return {"status": "clear"}
  detected = sorted(v["journal_entry_id"] for v in explaining_set["vouchers"])
  expected = sorted(override.get("expected_journal_entry_ids") or [])
  bound = override.get("force") is True and len(detected) == len(expected) and all(a == b for a, b in zip(detected, expected, strict=True))
  if not bound:
    return {"status": "blocked", "set": explaining_set, "force_rejected": override.get("force") is True}
  return {"status": "overridden", "set": explaining_set}


def already_explained_details(outcome: Mapping[str, Any]) -> dict[str, Any]:
  """The details block every door hands back for a 'blocked' outcome, so the dialog and the agent read one shape."""
  explaining_set = outcome["set"]
  return {
    "vouchers": explaining_set["vouchers"],
    "total": explaining_set["total"],
    "bank_account_number": explaining_set["bank_account_number"],
    "same_date": explaining_set["same_date"],
    "force_rejected": outcome["force_rejected"],
  }


def _sek(amount: Any) -> str:
  return f"{format_amount(amount)} kr"


def describe_explaining_set(explaining_set: Mapping[str, Any]) -> str:
  """ "A57 + A58 (1930, 2026-07-31, 88 250,00 kr)": the set as a human reads it."""
  labels = " + ".join(v["voucher_label"] for v in explaining_set["vouchers"])
  dates = sorted({v["entry_date"] for v in explaining_set["vouchers"]})
  when = dates[0] if len(dates) == 1 else f"{dates[0]} till {dates[-1]}"
  return f"{labels} ({explaining_set['bank_account_number']}, {when}, {_sek(explaining_set['total'])})"


DUPLICATE_CHECK_FAILED_NOTE = (
  "Dubblettkontrollen kunde inte köras vid stagingen: kontrollera manuellt att raden inte redan är bokförd "
  + "(verifikat utan bankkoppling på kontot) innan du godkänner. Kontrollen körs igen vid godkännandet."
)
"""Staged into preview.compliance_warning when a duplicate / already-explained check threw at stage time without force:
the stage fails open (the commit re-runs the check as the hard gate), but the approver must see that it did not run."""


async def guard_already_explained(
  session: AsyncSession, company_id: Any, transaction: str | Mapping[str, Any], override: Mapping[str, Any], options: Mapping[str, Any] | None = None
) -> Outcome:
  """Detect the explaining set for a bank row (an id or a row the caller holds, exactly like the detector) and bind
  the caller's override to it. A detector failure fails open without force; with force it is 'unverifiable', because
  an override that cannot be re-verified against the current set must never be honoured."""
  from api.invoices import service as invoices_service

  explaining_set = None
  try:
    explaining_set = await invoices_service.detect_explaining_voucher_set_for_transaction(session, company_id, transaction)
  except Exception as err:
    on_detect_error = (options or {}).get("onDetectError")
    if on_detect_error is not None:
      on_detect_error(err)
    if override.get("force") is True:
      return {"status": "unverifiable", "error": err}
  return bind_explained_override(explaining_set, override)


async def _append_dismissal(session: AsyncSession, company_id: Any, transaction_id: str, payload: dict[str, Any], audit: Mapping[str, Any]) -> None:
  await processing_history.append_processing_history_with_session(
    session,
    AppendEventInput(
      company_id=company_id,
      correlation_id=transaction_id,
      aggregate_type="BankTransaction",
      aggregate_id=transaction_id,
      event_type="BankTransactionDuplicateDismissed",
      payload=payload,
      actor=audit["actor"],
      occurred_at=datetime.now(UTC),
    ),
  )


async def record_explained_override(
  session: AsyncSession,
  company_id: Any,
  transaction_id: str,
  explaining_set: Mapping[str, Any],
  audit: Mapping[str, Any],
  on_error: Callable[[BaseException], Any] | None = None,
) -> None:
  """Durable record of an honoured override, written AFTER the booking succeeded (BFNAR 2013:2 p. 9.16). Best-effort:
  a failure here never undoes the booking. The payload is PII-safe by construction: ids, labels, amounts and dates
  only. `audit` is {actor, via}."""
  try:
    await _append_dismissal(
      session,
      company_id,
      transaction_id,
      {
        "transaction_id": transaction_id,
        "dismissed_journal_entry_ids": [v["journal_entry_id"] for v in explaining_set["vouchers"]],
        "dismissed_voucher_labels": [v["voucher_label"] for v in explaining_set["vouchers"]],
        "total_ore": int(js_math_round(to_double(explaining_set["total"]) * 100)),
        "bank_account_number": explaining_set["bank_account_number"],
        "same_date": explaining_set["same_date"],
        "via": audit["via"],
      },
      audit,
    )
  except Exception as err:
    if on_error is not None:
      on_error(err)


# ── 1:1: the single duplicate candidate (match_transaction_invoice) ──


def bind_duplicate_candidate_override(candidate: Mapping[str, Any] | None, override: Mapping[str, Any]) -> Outcome:
  """Pure binding check, same semantics as the dashboard and v1 match-invoice routes: without force a candidate
  blocks; with force the candidate detected now must be exactly the echoed one, and "no candidate" under force is a
  mismatch too."""
  if override.get("force") is not True:
    return {"status": "blocked", "candidate": candidate} if candidate else {"status": "clear"}
  expected = override.get("expected_journal_entry_id")
  if not candidate or not expected or candidate["journal_entry_id"] != expected:
    return {
      "status": "mismatch",
      "expected_journal_entry_id": expected,
      "detected_journal_entry_id": candidate["journal_entry_id"] if candidate else None,
    }
  return {"status": "overridden", "candidate": candidate}


async def guard_duplicate_payment_voucher(
  session: AsyncSession, company_id: Any, transaction: Mapping[str, Any], override: Mapping[str, Any], options: Mapping[str, Any] | None = None
) -> Outcome:
  """Detect the 1:1 duplicate candidate for an inbound bank row ({id, date, amount, currency, amount_sek?,
  exchange_rate?, cash_account_id?}) and bind the caller's override to it. The cash account scopes the scan to the account
  the money landed on; without one the whole 19xx range is scanned. A detection failure fails open without force; with force it
  is a mismatch."""
  from api.invoices import service as invoices_service

  candidate = None
  try:
    candidate = await invoices_service.detect_duplicate_payment_voucher(
      session,
      {
        "companyId": company_id,
        "transactionId": transaction["id"],
        "transactionDate": transaction["date"],
        "transactionAmount": to_double(transaction["amount"]),
        "transactionCurrency": transaction.get("currency"),
        "transactionAmountSek": transaction.get("amount_sek"),
        "transactionExchangeRate": transaction.get("exchange_rate"),
        "cashAccountId": transaction.get("cash_account_id"),
      },
    )
  except Exception as err:
    on_detect_error = (options or {}).get("onDetectError")
    if on_detect_error is not None:
      on_detect_error(err)
    if override.get("force") is True:
      return {"status": "mismatch", "expected_journal_entry_id": override.get("expected_journal_entry_id"), "detected_journal_entry_id": None}
  return bind_duplicate_candidate_override(candidate, override)


async def record_duplicate_candidate_override(
  session: AsyncSession,
  company_id: Any,
  transaction_id: str,
  candidate: Mapping[str, Any],
  audit: Mapping[str, Any],
  on_error: Callable[[BaseException], Any] | None = None,
) -> None:
  """Same durable record for the 1:1 override; the singular payload shape categorize-core writes."""
  try:
    await _append_dismissal(
      session,
      company_id,
      transaction_id,
      {
        "transaction_id": transaction_id,
        "dismissed_journal_entry_id": candidate["journal_entry_id"],
        "dismissed_voucher_label": candidate["voucher_label"],
        "amount_ore": int(js_math_round(to_double(candidate["amount"]) * 100)),
        "entry_date": candidate["entry_date"],
        "amount_verified": candidate["amount_verified"],
        "unverified_reason": candidate["unverified_reason"],
        "via": audit["via"],
      },
      audit,
    )
  except Exception as err:
    if on_error is not None:
      on_error(err)
