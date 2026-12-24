"""TS-behavior fakes for the owner stubs purchasing's routes reach (fake_if_stubbed: each applies only while the owner's
function is still a PortStub, so the cases run the real port once the owner lands)."""

import math
import os
import re
from collections.abc import Mapping
from typing import Any, Literal

import pytest
from api.agent import service as agent
from api.arkiv import service as arkiv
from api.common.api_schemas import purchasing as purchasing_schemas
from api.common.format import intl_decimal
from api.currency.currency_utils import resolve_sek_amount
from api.documents import core_receipt_matcher as matcher
from api.documents.underlag_bank_candidates import bank_amount_goes_the_way, direction_when_named, underlag_payment_direction
from api.expenses.receipt_hunt.select import _js_date_ms
from api.money import round_ore_double, to_double
from api.public_v1 import service as public_v1
from api.salary import service as salary_service
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.transactions.payments import signed_payment
from api.vat import service as vat
from sqlalchemy import text

# src/lib/salary/account-mapping.ts LINE_ITEM_ACCOUNTS (the entries purchasing reads).
_LINE_ITEM_ACCOUNTS = {"mileage_taxfree": "7331", "mileage_taxable": "7332", "expense_reimbursement": "2820"}


def get_line_item_account(item_type: str, employment_type: str = "employee") -> str:
  return _LINE_ITEM_ACCOUNTS[item_type]


class PayrollConfigMissingError(Exception):
  code = "SALARY_PAYROLL_CONFIG_MISSING"

  def __init__(self, year: int) -> None:
    super().__init__(f"Payroll rates for {year} are not loaded yet; payroll, trips and allowances dated {year} cannot be calculated until they are.")
    self.year = year


def _camel(name: str) -> str:
  return re.sub(r"_([a-z0-9])", lambda m: m.group(1).upper(), name)


# src/lib/salary/payroll-config.ts loadPayrollConfig: the row's columns as camelCase keys, numerics as JS numbers.
async def load_payroll_config(session: Any, year: int) -> dict[str, Any]:
  row = (await session.execute(text("SELECT * FROM salary_payroll_config WHERE config_year = :y"), {"y": year})).mappings().first()
  if row is None:
    raise PayrollConfigMissingError(year)
  out: dict[str, Any] = {}
  for key, value in row.items():
    if key in ("id", "created_at"):
      continue
    out[_camel(key)] = to_double(value) if value is not None and not isinstance(value, int | bool) else value
  out["avgifterReduced65plus"] = out.pop("avgifterReduced65Plus", out.get("avgifterReduced65plus"))
  return out


# src/lib/salary/expense-claim-lines.ts findPayslipLineForClaim
async def find_payslip_line_for_claim(session: Any, company_id: Any, claim_id: str) -> dict[str, Any] | None:
  row = (
    (
      await session.execute(
        text("""
          SELECT sli.id::text AS line_id, sr.id::text AS salary_run_id, sr.status AS run_status, sr.period_year, sr.period_month
            FROM salary_line_items sli
            LEFT JOIN salary_run_employees sre ON sre.id = sli.salary_run_employee_id
            LEFT JOIN salary_runs sr ON sr.id = sre.salary_run_id
           WHERE sli.company_id = CAST(:c AS uuid) AND sli.source_expense_claim_id = CAST(:id AS uuid)
        """),
        {"c": str(company_id), "id": claim_id},
      )
    )
    .mappings()
    .first()
  )
  if row is None or row["salary_run_id"] is None:
    return None
  return dict(row)


# src/lib/api/v1/check-period-lock.ts checkPeriodLock
async def check_period_lock(session: Any, company_id: Any, date: str) -> dict[str, Any]:
  lock_through = (
    await session.execute(text("SELECT bookkeeping_locked_through::text FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": str(company_id)})
  ).scalar_one_or_none()
  if lock_through and date <= lock_through:
    return {"locked": True, "reason": "company_lock_date_covers"}
  period = (
    (
      await session.execute(
        text("""
          SELECT id::text AS id, is_closed, locked_at FROM fiscal_periods
           WHERE company_id = CAST(:c AS uuid) AND period_start <= CAST(CAST(:d AS text) AS date) AND period_end >= CAST(CAST(:d AS text) AS date)
        """),
        {"c": str(company_id), "d": date},
      )
    )
    .mappings()
    .first()
  )
  if period is None:
    return {"locked": False, "reason": "no_fiscal_period"}
  if period["is_closed"]:
    return {"locked": True, "reason": "period_is_closed", "fiscal_period_id": period["id"]}
  if period["locked_at"]:
    return {"locked": True, "reason": "period_locked_at_set", "fiscal_period_id": period["id"]}
  return {"locked": False, "fiscal_period_id": period["id"]}


# src/lib/vat/supplier-invoice-line-checks.ts treatmentDeductsInputVat / defaultVatRateForTreatment
def treatment_deducts_input_vat(vat_treatment: str | None) -> bool:
  return (vat_treatment or "") not in ("exempt", "export")


def default_vat_rate_for_treatment(vat_treatment: str | None) -> float:
  match vat_treatment:
    case "reduced_12":
      return 0.12
    case "reduced_6":
      return 0.06
    case "reverse_charge" | "export" | "exempt":
      return 0
    case _:
      return 0.25


# src/lib/vat/vat-rate-unit.ts normalizeVatRateToFraction
def normalize_vat_rate_to_fraction(rate: Any) -> float:
  try:
    n = float(rate)
  except (TypeError, ValueError):
    return 0
  if n != n or n in (float("inf"), float("-inf")) or n < 0:
    return 0
  fraction = n / 100 if n > 1 else n
  return fraction if fraction <= 1 else 0


# src/lib/arkiv/flag.ts arkivSectionRollout / isArkivSectionEnabled
def arkiv_section_rollout() -> Literal["all"] | list[str]:
  raw = (os.environ.get("ARKIV_COMPANY_IDS") or "").strip()
  if not raw:
    return []
  if raw == "*":
    return "all"
  return list(dict.fromkeys(s.strip() for s in raw.split(",") if s.strip()))


def is_arkiv_section_enabled(company_id: str | None) -> bool:
  if not company_id:
    return False
  rollout = arkiv.arkiv_section_rollout()
  return rollout == "all" or str(company_id) in rollout


# src/lib/agent-context/underlag-candidates.ts scoreUnderlagCandidates (pure), with its CANDIDATE_MIN_CONFIDENCE and
# CANDIDATE_LIMIT; the receipt-hunt cases need the real scoring seams (the 0.60 floor, the ambiguity margin).
_CANDIDATE_MIN_CONFIDENCE = 0.6
_CANDIDATE_LIMIT = 3


def _finite_nonzero(value: Any) -> bool:
  return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value) and value != 0


def _extraction_signals(extracted: Any) -> dict[str, Any]:
  data = extracted if isinstance(extracted, Mapping) else {}
  supplier = data.get("supplier") or {}
  invoice = data.get("invoice") or {}
  totals = data.get("totals") or {}
  name = supplier.get("name")
  return {
    "supplier": (name.strip() if isinstance(name, str) else "") or None,
    "date": invoice.get("invoiceDate"),
    "total": None if data.get("totalSource") == "prominent" else totals.get("total"),
    "vat": totals.get("vatAmount"),
    "currency": (invoice.get("currency") or "SEK").upper(),
    "prominentAmounts": [a for a in (data.get("prominentAmounts") or []) if _finite_nonzero(a.get("amount"))],
  }


def score_underlag_candidates(tx: Mapping[str, Any], items: list[Any]) -> list[dict[str, Any]]:
  if tx.get("amount") is None or not tx.get("date"):
    return []
  tx_amount = to_double(tx["amount"])
  tx_currency = (tx.get("currency") or "SEK").upper()
  tx_sek = tx_amount if tx_currency == "SEK" else to_double(resolve_sek_amount(tx_amount, tx.get("amount_sek"), tx.get("currency"), tx.get("exchange_rate")))
  tx_date_ms = _js_date_ms(str(tx["date"]))
  tx_merchant = tx.get("merchant_name") or tx.get("description") or ""

  scored: list[dict[str, Any]] = []
  for item in items:
    sig = _extraction_signals(item.get("extracted_data"))
    if not sig["date"] and sig["total"] is None and not sig["prominentAmounts"]:
      continue
    # Never a purchase for money that came in, nor a refund or a credit note for money that went out (crm#1779).
    if not bank_amount_goes_the_way(tx_amount, direction_when_named(underlag_payment_direction(item.get("extracted_data")), sig["supplier"])):
      continue
    amount_variance = matcher.amount_variance_for_match(sig["total"], sig["currency"], item.get("sek_total"), tx_amount, tx_currency, tx_sek)
    date_variance = abs((_js_date_ms(sig["date"]) - tx_date_ms) / (1000 * 60 * 60 * 24)) if sig["date"] else math.inf
    fallback = (
      matcher.best_prominent_amount_variance(sig["prominentAmounts"], sig["currency"], tx_amount, tx_currency, tx_sek)
      if sig["total"] is None and amount_variance is None and date_variance <= matcher.DATE_TOLERANCE_DAYS
      else None
    )
    if fallback is not None:
      amount_variance = fallback.variance
    if amount_variance is None:
      continue
    similarity = matcher.calculate_merchant_similarity(sig["supplier"], tx_merchant) if sig["supplier"] else 0
    converted = sig["currency"] != tx_currency and item.get("sek_total") is not None
    result = matcher.calculate_match_confidence(
      date_variance,
      amount_variance,
      similarity,
      matcher.DATE_TOLERANCE_DAYS,
      matcher.CONVERTED_AMOUNT_TOLERANCE_PERCENT if converted else matcher.AMOUNT_TOLERANCE_PERCENT,
    )
    confidence = result.confidence
    reasons = list(result.match_reasons)
    if fallback is not None:
      confidence = round_ore_double(confidence * matcher.FALLBACK_CONFIDENCE_FACTOR)
      label = f" ({fallback.label})" if fallback.label else ""
      reasons = [
        f"{r} i dokumentet: {intl_decimal(fallback.amount)} {sig['currency']}{label}" if r.startswith(("Exakt belopp", "Belopp ±")) else r for r in reasons
      ]
    if confidence < _CANDIDATE_MIN_CONFIDENCE:
      continue
    compared = (fallback.amount, None) if fallback is not None else (sig["total"], item.get("sek_total"))
    agrees = matcher.amount_agrees_for_match(compared[0], sig["currency"], compared[1], tx_amount, tx_currency, tx_sek) is True
    scored.append(
      {
        "inbox_item_id": item["id"],
        "document_id": item.get("document_id"),
        "merchant_name": sig["supplier"],
        "receipt_date": sig["date"],
        "total_amount": sig["total"],
        "vat_amount": sig["vat"],
        "currency": sig["currency"],
        "confidence": confidence,
        "amountSource": "prominent" if fallback is not None else "total",
        "amountAgrees": agrees,
        "matchReasons": reasons,
        "channelContext": item.get("channel_context"),
      }
    )
  # A document whose amount is the row's own sum wins over one that is only near it (crm#1962).
  ranked = [c for c in scored if c["amountAgrees"]] or scored
  ranked.sort(key=lambda c: -c["confidence"])
  return ranked[:_CANDIDATE_LIMIT]


# src/lib/pending-operations/risk-tiers.ts getRiskLevel, for the one operation purchasing stages (unknown is 'high').
def get_risk_level(operation_type: str, params: Any = None) -> str:
  return "medium" if operation_type == "attach_document_to_transaction" else "high"


# src/lib/payments/orders/signed-payment.ts findSignedBankPayment, over status.ts SIGNED_PAYMENT_ORDER_STATUSES
async def find_signed_bank_payment(session: Any, company_id: Any, supplier_invoice_id: str) -> dict[str, Any] | None:
  row = (
    (
      await session.execute(
        text("""
          SELECT id::text AS id, status, requested_execution_date::text AS requested_execution_date FROM payment_orders
           WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = CAST(:id AS uuid)
             AND status IN ('awaiting_signature', 'awaiting_second_signer', 'accepted')
           ORDER BY created_at DESC LIMIT 1
        """),
        {"c": str(company_id), "id": supplier_invoice_id},
      )
    )
    .mappings()
    .first()
  )
  return dict(row) if row is not None else None


# src/lib/payments/orders/signed-payment.ts signedBankPaymentDetails
def signed_bank_payment_details(payment: Mapping[str, Any]) -> dict[str, Any]:
  return {
    "payment_order_id": payment["id"],
    "payment_order_status": payment["status"],
    "requested_execution_date": payment["requested_execution_date"],
  }


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, agent, "score_underlag_candidates", score_underlag_candidates)
  fake_if_stubbed(monkeypatch, agent, "get_risk_level", get_risk_level)
  fake_if_stubbed(monkeypatch, arkiv, "arkiv_section_rollout", arkiv_section_rollout)
  fake_if_stubbed(monkeypatch, arkiv, "is_arkiv_section_enabled", is_arkiv_section_enabled)
  fake_if_stubbed(monkeypatch, vat, "normalize_vat_rate_to_fraction", normalize_vat_rate_to_fraction)
  fake_if_stubbed(monkeypatch, vat, "treatment_deducts_input_vat", treatment_deducts_input_vat)
  fake_if_stubbed(monkeypatch, vat, "default_vat_rate_for_treatment", default_vat_rate_for_treatment)
  # The request schema imported the two by name.
  fake_if_stubbed(monkeypatch, purchasing_schemas, "treatment_deducts_input_vat", treatment_deducts_input_vat)
  fake_if_stubbed(monkeypatch, purchasing_schemas, "default_vat_rate_for_treatment", default_vat_rate_for_treatment)
  fake_if_stubbed(monkeypatch, salary_service, "load_payroll_config", load_payroll_config)
  fake_if_stubbed(monkeypatch, salary_service, "get_line_item_account", get_line_item_account)
  fake_if_stubbed(monkeypatch, salary_service, "find_payslip_line_for_claim", find_payslip_line_for_claim)
  fake_if_stubbed(monkeypatch, public_v1, "check_period_lock", check_period_lock)
  fake_if_stubbed(monkeypatch, signed_payment, "find_signed_bank_payment", find_signed_bank_payment)
  fake_if_stubbed(monkeypatch, signed_payment, "signed_bank_payment_details", signed_bank_payment_details)
