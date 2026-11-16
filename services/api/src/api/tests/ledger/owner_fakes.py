"""TS-behavior fakes for the owner-module stubs the ledger.api.01 route cases reach. Each replaces its stub only while
the stub's body still raises PortStub (fake_if_stubbed), so the cases run the real port once the owner lands. Each
fake is the TS function it stands in for, translated line for line.
"""

from typing import Any
from uuid import UUID

import pytest
from api.agent import service as agent_service
from api.common.errors import error_response, error_response_from_code
from api.common.zod import UNDEFINED
from api.invoices import service as invoices_service
from api.onboarding import service as onboarding_service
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


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, agent_service, "session_failure_response", session_failure_response)
  fake_if_stubbed(monkeypatch, vat_service, "is_vat_treatment_allowed_for_account_class", is_vat_treatment_allowed_for_account_class)
  fake_if_stubbed(monkeypatch, vat_service, "default_rate_for_vat_treatment", default_rate_for_vat_treatment)
  fake_if_stubbed(monkeypatch, vat_service, "is_vat_box_account", is_vat_box_account)
  fake_if_stubbed(monkeypatch, invoices_service, "escape_like_pattern", escape_like_pattern)
  fake_if_stubbed(monkeypatch, onboarding_service, "guard_sandbox", guard_sandbox)
