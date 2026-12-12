"""TS-behavior fakes for the owner-module stubs the ledger route and service cases reach (ledger.api.01, .07). Each replaces its stub only while
the stub's body still raises PortStub (fake_if_stubbed), so the cases run the real port once the owner lands. Each
fake is the TS function it stands in for, translated line for line.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.agent import service as agent_service
from api.closing import service as closing_service
from api.common.errors import error_response, error_response_from_code
from api.common.zod import UNDEFINED
from api.invoices import service as invoices_service
from api.money import from_double, round_ore_double
from api.onboarding import service as onboarding_service
from api.reports import service as reports_service
from api.reports.service import PaymentsAsOf
from api.vat import service as vat_service
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def fake_if_stubbed(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, fake: Any) -> None:
  """Replace `module.name` with `fake` while its body is still a PortStub. Recognised by the code rather than by a
  probe call: an async stub only builds a coroutine when called, and the real port may not accept a probe."""
  if "PortStub" in getattr(module, name).__code__.co_names:
    monkeypatch.setattr(module, name, fake)


# src/lib/operations/session.ts sessionFailureResponse
def session_failure_response(outcome: Any, log: Any, request_id: str) -> Any:
  if outcome.error is not None:
    return error_response(outcome.error, log, request_id=request_id)
  return error_response_from_code(
    outcome.code,
    log,
    request_id=request_id,
    details=outcome.details if outcome.details is not None else UNDEFINED,
    message_sv=outcome.message_sv or None,
  )


# src/lib/vat/account-vat-treatment.ts
_REVENUE_RUTA: dict[str, str | None] = {
  "standard_25": "ruta05",
  "reduced_12": "ruta05",
  "reduced_6": "ruta05",
  "exempt": "ruta42",
  "reverse_charge_domestic": "ruta41",
  "reverse_charge_eu_goods": "ruta35",
  "reverse_charge_eu_services": "ruta39",
  "triangulation_eu_goods": "ruta38",
  "own_use": "ruta06",
  "export_goods": "ruta36",
  "export_services": "ruta40",
  "vmb": "ruta07",
  "rental_voluntary": "ruta08",
  "oss": None,
}


def resolve_vat_treatment_ruta(treatment: str, account_class: float, account_number: str | None = None) -> dict[str, str] | None:
  if account_class == 3:
    box = _REVENUE_RUTA.get(treatment)
    return {"box": box, "side": "credit"} if box else None
  if not (4 <= account_class <= 6):
    return None
  if treatment == "triangulation_eu_goods":
    return {"box": "ruta37", "side": "debit"}
  if treatment == "import_goods":
    return {"box": "ruta50", "side": "debit"}
  if treatment == "reverse_charge_eu_goods":
    return {"box": "ruta20", "side": "debit"}
  if treatment == "reverse_charge_eu_services":
    return {"box": "ruta21", "side": "debit"}
  if treatment == "reverse_charge_non_eu_services":
    return {"box": "ruta22", "side": "debit"}
  if treatment == "reverse_charge_domestic":
    known_service = account_number is not None and account_number in ("4425", "4426", "4427")
    return {"box": "ruta23" if account_class == 4 and not known_service else "ruta24", "side": "debit"}
  return None


def is_vat_treatment_allowed_for_account_class(treatment: str, account_class: float) -> bool:
  if account_class == 3:
    return treatment in _REVENUE_RUTA
  return resolve_vat_treatment_ruta(treatment, account_class) is not None


def default_rate_for_vat_treatment(treatment: str, account_class: float) -> float | None:
  if treatment == "standard_25":
    return 0.25
  if treatment == "reduced_12":
    return 0.12
  if treatment == "reduced_6":
    return 0.06
  if treatment == "exempt":
    return 0
  if treatment in ("vmb", "oss"):
    return None
  if treatment == "rental_voluntary":
    return 0.25
  if treatment in ("export_goods", "export_services"):
    return 0
  if treatment == "triangulation_eu_goods":
    return 0
  if treatment in ("own_use", "import_goods"):
    return 0.25
  return 0.25 if 4 <= account_class <= 6 else 0


# src/lib/vat/account-vat-box.ts
def is_vat_box_account(account_number: str) -> bool:
  return len(account_number) == 4 and account_number.startswith("26") and account_number[2:].isdigit() and account_number.isascii() and account_number != "2650"


# src/lib/sandbox/guard.ts
async def guard_sandbox(session: AsyncSession, company_id: UUID) -> JSONResponse | None:
  is_sandbox = (await session.execute(text("SELECT is_sandbox FROM company_settings WHERE company_id = :c"), {"c": company_id})).scalar_one_or_none()
  if is_sandbox is True:
    return JSONResponse(
      {
        "error": "Inte tillgängligt i sandlådan. Skapa ett konto för att använda AI-assistenten och externa tjänster.",
        "error_en": "Not available in the sandbox. Create an account to use the AI assistant and external services.",
        "sandbox_blocked": True,
      },
      status_code=403,
    )
  return None


# src/lib/invoices/duplicate-payment-guard.ts escapeLikePattern
def escape_like_pattern(value: str) -> str:
  truncated = value[:200] if len(value) > 200 else value
  return truncated.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# src/lib/reports/reskontra-payments.ts fetchPaymentsAsOf, resolveOutstandingAsOf/outstandingAsOf, todayIsoDate
def _num(value: Any) -> float:
  """`Number(value) || 0`."""
  if value is None:
    return 0.0
  f = float(value)
  return 0.0 if f != f else f


async def fetch_payments_as_of(session: AsyncSession, table: str, invoice_id_column: str, company_id: UUID | str, as_of_date: str) -> PaymentsAsOf:
  assert table in ("invoice_payments", "supplier_invoice_payments") and invoice_id_column in ("invoice_id", "supplier_invoice_id")
  rows = await session.execute(
    text(f"SELECT {invoice_id_column} AS invoice_id, amount, payment_date FROM {table} WHERE company_id = :c ORDER BY id"), {"c": company_id}
  )
  paid_through: dict[str, Decimal] = {}
  has_rows: set[str] = set()
  for row in rows:
    if not row.invoice_id:
      continue
    invoice_id = str(row.invoice_id)
    has_rows.add(invoice_id)
    if row.payment_date and row.payment_date.isoformat() <= as_of_date:
      prev = float(paid_through.get(invoice_id, 0))
      paid_through[invoice_id] = from_double(round_ore_double(prev + _num(row.amount)))
  return PaymentsAsOf(paid_through=paid_through, has_rows=has_rows)


def outstanding_as_of(invoice: dict[str, Any], total: Decimal, live_outstanding: Decimal, payments: PaymentsAsOf, as_of_date: str) -> Decimal:
  if invoice["id"] in payments.has_rows:
    paid = payments.paid_through.get(invoice["id"], Decimal(0))
    return from_double(round_ore_double(float(total) - float(paid)))
  if invoice.get("paid_at"):
    return live_outstanding if str(invoice["paid_at"])[:10] <= as_of_date else total
  if payments.credited_after is not None and invoice["id"] in payments.credited_after:
    return total
  return live_outstanding


def today_iso_date() -> str:
  return date.today().isoformat()


# year_end_chain_entry_ids (20261024140100), its year-end chain: the period's posted or reversed year_end entries and
# the stornos and rättelser of a reversed year_end entry (company-wide). Its third part, a resultatavslut booked outside
# the year-end run, reads closing's result_closing_entry_ids (a stub too); no ledger test books one.
async def year_end_chain_entry_ids(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str) -> list[UUID]:
  rows = await session.execute(
    text("""
      WITH ye_reversed AS (
        SELECT y.id FROM public.journal_entries y
        WHERE y.company_id = CAST(:c AS uuid) AND y.source_type = 'year_end' AND y.status = 'reversed'
      )
      SELECT DISTINCT e.id
      FROM public.journal_entries e
      WHERE e.company_id = CAST(:c AS uuid)
        AND e.fiscal_period_id = CAST(:p AS uuid)
        AND e.status IN ('posted', 'reversed')
        AND e.id IN (
          SELECT a.id FROM public.journal_entries a WHERE a.company_id = CAST(:c AS uuid) AND a.source_type = 'year_end'
          UNION
          SELECT b.id FROM public.journal_entries b WHERE b.reverses_id IN (SELECT id FROM ye_reversed)
          UNION
          SELECT x.id FROM public.journal_entries x WHERE x.correction_of_id IN (SELECT id FROM ye_reversed)
        )
      ORDER BY e.id
    """),
    {"c": str(company_id), "p": str(fiscal_period_id)},
  )
  return list(rows.scalars())


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, closing_service, "year_end_chain_entry_ids", year_end_chain_entry_ids)
  fake_if_stubbed(monkeypatch, agent_service, "session_failure_response", session_failure_response)
  fake_if_stubbed(monkeypatch, vat_service, "is_vat_treatment_allowed_for_account_class", is_vat_treatment_allowed_for_account_class)
  fake_if_stubbed(monkeypatch, vat_service, "default_rate_for_vat_treatment", default_rate_for_vat_treatment)
  fake_if_stubbed(monkeypatch, vat_service, "is_vat_box_account", is_vat_box_account)
  fake_if_stubbed(monkeypatch, invoices_service, "escape_like_pattern", escape_like_pattern)
  fake_if_stubbed(monkeypatch, onboarding_service, "guard_sandbox", guard_sandbox)
  fake_if_stubbed(monkeypatch, reports_service, "fetch_payments_as_of", fetch_payments_as_of)
  fake_if_stubbed(monkeypatch, reports_service, "outstanding_as_of", outstanding_as_of)
  fake_if_stubbed(monkeypatch, reports_service, "today_iso_date", today_iso_date)
