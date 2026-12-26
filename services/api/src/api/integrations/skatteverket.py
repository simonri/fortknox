"""Core's side of the boundary to the Skatteverket integration: the contracts of its registry `services` for the filed
VAT declarations (port of src/lib/skatteverket/declaration-status.ts) and for the AGI pre-validation and the manual skattekonto
sync (src/lib/skatteverket/extension-actions.ts), with the mapping of the last two onto an OperationOutcome.

Core never imports api.skatteverket's integration code: the service is looked up in the registry, and with the integration
not registered every door answers EXTENSION_DISABLED. The integration's own routes run the same functions, so the capability gate,
the connection and the audit row are one implementation. A failure is {ok: False, code, http_status, error, details?}; its
details.skv_code carries Skatteverket's own auth code when the connection is the cause."""

from collections.abc import Mapping
from typing import Any, Literal, NotRequired, TypedDict

from api.accounts.ops import LedgerOperationContext, OperationOutcome, failure
from api.common.shared_types import VatPeriodType
from api.integrations.registry import extension_registry

FETCH_VAT_DECLARATION_STATUS_SERVICE = "fetchVatDeclarationStatus"
VALIDATE_AGI_UPPGIFT_SERVICE = "validateAgiUppgift"
SYNC_SKATTEKONTO_NOW_SERVICE = "syncSkattekontoNow"
PREVIEW_SKATTEKONTO_SYNC_SERVICE = "previewSkattekontoSync"

type SkvVatDeclarationState = Literal["submitted", "decided", "both"]
type AgiUppgift = Literal["huvuduppgift", "individuppgift"]


class SkvVatDeclarationStatusInput(TypedDict):
  """What fetchVatDeclarationStatus takes. It answers {ok: True, redovisare, redovisningsperiod, submitted, decided}, the last two
  Skatteverket's /inlamnat and /beslutat bodies, None when there is none or it was not asked for."""

  periodType: VatPeriodType
  year: int
  # 1-12 for monthly, 1-4 for quarterly, 1 for yearly.
  period: int
  # Defaults to 'both'.
  state: NotRequired[SkvVatDeclarationState]


def _service(key: str) -> Any:
  extension = extension_registry.get("skatteverket")
  return (extension.services or {}).get(key) if extension is not None else None


def _disabled() -> OperationOutcome:
  # EXTENSION_DISABLED's registry copy names no feature (several raise it): these doors say which one.
  return failure("EXTENSION_DISABLED", message_sv="Skatteverket-integrationen är inte aktiverad i denna miljö.", details={"extension": "skatteverket"})


def _to_failure(result: Mapping[str, Any]) -> OperationOutcome:
  return failure(result["code"], message_sv=result["error"], details=result.get("details"))


async def validate_agi_at_skatteverket(ctx: LedgerOperationContext, uppgift: AgiUppgift, payload: Mapping[str, Any]) -> OperationOutcome:
  """Pre-validate one AGI huvuduppgift or individuppgift: data {status, fel}. Saves nothing at Skatteverket; the only local write
  is the audit row."""
  validate = _service(VALIDATE_AGI_UPPGIFT_SERVICE)
  if validate is None:
    return _disabled()
  result = await validate(ctx.session, str(ctx.user_id), str(ctx.company_id), {"uppgift": uppgift, "payload": payload})
  return OperationOutcome(ok=True, data=result["data"]) if result["ok"] else _to_failure(result)


async def sync_skattekonto_from_skatteverket(ctx: LedgerOperationContext, *, dry_run: bool = False) -> OperationOutcome:
  """Fetch the skattekonto (saldo and transactions) now and store it, instead of waiting for the hourly cron: data {booked,
  upcoming, skipped, saldoSkatteverket, saldoKronofogden, syncedAt}. Books nothing. The dry run checks the gate and the connection
  locally and never calls Skatteverket."""
  service = _service(PREVIEW_SKATTEKONTO_SYNC_SERVICE if dry_run else SYNC_SKATTEKONTO_NOW_SERVICE)
  if service is None:
    return _disabled()
  result = await service(ctx.session, str(ctx.user_id), str(ctx.company_id))
  if not result["ok"]:
    return _to_failure(result)
  if not dry_run:
    return OperationOutcome(ok=True, data=result["data"])
  will = "fetch the skattekonto saldo and transactions from Skatteverket and store them; nothing is booked"
  return OperationOutcome(ok=True, dry_run=True, preview={**result["data"], "will": will})
