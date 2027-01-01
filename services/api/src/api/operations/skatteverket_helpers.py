# ruff: noqa: E501 (the operations' prose, verbatim)
"""Skatteverket helper operations that talk to Skatteverket but file nothing (port of src/lib/operations/skatteverket-helpers.ts): AGI
pre-validation (/kontrollera, Skatteverket saves nothing) and the manual skattekonto sync (fetches saldo and transactions, books nothing).
Core never imports the Skatteverket integration: the rules are reached through its registry services (api.integrations.skatteverket), the
same functions the integration's dashboard routes call.

MCP: the huvuduppgift validation is a read tool. The individuppgift validation is v1 only: its payload carries the payee's personnummer
(betalningsmottagarId), and an agent validates a salary run's AGI through gnubok_generate_agi / gnubok_agi_submit, which build the
individuppgifter from the run. The sync is v1 only (an MCP write would stage an approval for what is a read of Skatteverket's data; the
hourly cron keeps it fresh)."""

from typing import Literal

from pydantic import Field

from api.common.zod import ZInt, ZMoney, ZodModel, ZString
from api.integrations.skatteverket import AgiUppgift, sync_skattekonto_from_skatteverket, validate_agi_at_skatteverket
from api.operations.types import Fields, NoInput, Operation, OperationContext, OperationDocs, OperationHttpBinding, OperationMcpBinding, OperationOutcome
from api.salary.agi.kontrollera_schemas import AGIKontrolleraHUSchema, AGIKontrolleraIUSchema

_META: Fields = {"request_id": "req_…", "api_version": "2026-05-12"}

type _KontrollStatus = Literal["OK", "INFO", "ARENDE", "STOPP", "AVVISANDE"]


class KontrollsvarFelOutput(ZodModel):
  status: _KontrollStatus
  felmeddelande: ZString | None


class KontrollsvarOutput(ZodModel):
  uppgift: AgiUppgift
  status: _KontrollStatus = Field(
    description="Skatteverket's verdict: OK, INFO (notes only), ARENDE (would open a case), STOPP or AVVISANDE (would be refused)."
  )
  fel: list[KontrollsvarFelOutput] = Field(description="Each finding with its own severity; empty when status is OK.")


class SkattekontoSyncOutput(ZodModel):
  booked: ZInt = Field(description="New or status-promoted booked rows.")
  upcoming: ZInt = Field(description="New or updated upcoming rows.")
  skipped: ZInt = Field(description="Rows dropped because Skatteverket omitted a required field.")
  saldo_skatteverket: ZMoney = Field(description="Balance at Skatteverket after the sync (negative = debt).")
  saldo_kronofogden: ZMoney
  synced_at: ZString


async def _validate(ctx: OperationContext, uppgift: AgiUppgift, payload: Fields) -> OperationOutcome:
  outcome = await validate_agi_at_skatteverket(ctx, uppgift, payload)
  if not outcome.ok or outcome.dry_run:
    return outcome
  fel = [{"status": found["status"], "felmeddelande": found.get("felmeddelande")} for found in outcome.data["fel"]]
  return OperationOutcome(ok=True, data={"uppgift": uppgift, "status": outcome.data["status"], "fel": fel})


async def _validate_huvuduppgift(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await _validate(ctx, "huvuduppgift", input_)


async def _validate_individuppgift(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await _validate(ctx, "individuppgift", input_)


async def _sync(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await sync_skattekonto_from_skatteverket(ctx, dry_run=dry_run)
  if not outcome.ok or outcome.dry_run:
    return outcome
  synced = outcome.data
  return OperationOutcome(
    ok=True,
    data={
      "booked": synced["booked"],
      "upcoming": synced["upcoming"],
      "skipped": synced["skipped"],
      "saldo_skatteverket": synced["saldoSkatteverket"],
      "saldo_kronofogden": synced["saldoKronofogden"],
      "synced_at": synced["syncedAt"],
    },
  )


_SKV_ERROR_CODES = (
  "EXTENSION_DISABLED",
  "SKATTEVERKET_CAPABILITY_BLOCKED",
  "SKATTEVERKET_NOT_CONNECTED",
  "SKATTEVERKET_ACCESS_DENIED",
  "SKATTEVERKET_RATE_LIMITED",
  "SKATTEVERKET_API_ERROR",
)

_CONNECTION_PITFALL = "Needs a live Skatteverket connection: 401 SKATTEVERKET_NOT_CONNECTED when the company has none or it expired (personal BankID sessions last about ten hours by design). Only a person can reconnect; do not retry until they confirm."

_EXAMPLE_KONTROLLSVAR: Fields = {
  "status": "INFO",
  "fel": [{"status": "INFO", "felmeddelande": "Summa skatteavdrag är 0."}],
}

SKATTEVERKET_AGI_VALIDATE_HUVUDUPPGIFT = Operation(
  id="skatteverket.agi-validate-huvuduppgift",
  kind="read",
  scope="compliance:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Pre-validate an AGI huvuduppgift at Skatteverket without filing anything.",
    description="Sends one arbetsgivardeklaration huvuduppgift (AGI API v1.7 section 7: agRegistreradId, redovisningsPeriod, the totals) to Skatteverket's /kontrollera and answers its kontrollsvar: an overall status and each finding. Skatteverket saves nothing; the only local write is the regulator audit row. Uses the calling user's own Skatteverket connection. Live call, not cached.",
    use_when="Checking a hand-built or externally generated huvuduppgift before filing it, e.g. from a payroll system outside Fortknox.",
    do_not_use_for="Filing (POST /salary-runs/{id}/generate-agi, then the BankID-signed submission) or checking a salary run booked in Fortknox (the submission flow validates it).",
    pitfalls=(
      _CONNECTION_PITFALL,
      "redovisningsPeriod is YYYYMM and no earlier than 201807; amounts are whole kronor.",
      "A payload that breaks the v1.7 schema answers 400 VALIDATION_ERROR before anything reaches Skatteverket.",
      "status OK or INFO means Skatteverket would accept the figures; it never checks them against the books.",
    ),
    example={
      "request": {"agRegistreradId": "165560000167", "redovisningsPeriod": "202609", "summaSkatteavdr": 0},
      "response": {"data": {"uppgift": "huvuduppgift", **_EXAMPLE_KONTROLLSVAR}, "meta": _META},
    },
  ),
  input=AGIKontrolleraHUSchema,
  output=KontrollsvarOutput,
  error_codes=_SKV_ERROR_CODES,
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/skatteverket/agi/validate-huvuduppgift"),
  mcp=OperationMcpBinding(
    name="gnubok_agi_validate_huvuduppgift",
    title="Validate AGI Huvuduppgift",
    description="Pre-validate one AGI huvuduppgift (employer totals for a month) at Skatteverket /kontrollera. Files nothing; answers the kontrollsvar status and findings. Needs a live Skatteverket connection.",
    keywords=("arbetsgivardeklaration", "agi", "huvuduppgift", "kontrollera agi", "förhandsgranska agi"),
  ),
  run=_validate_huvuduppgift,
)

SKATTEVERKET_AGI_VALIDATE_INDIVIDUPPGIFT = Operation(
  id="skatteverket.agi-validate-individuppgift",
  kind="read",
  scope="compliance:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Pre-validate one AGI individuppgift at Skatteverket without filing anything.",
    description="Sends one individuppgift (AGI API v1.7 section 8: the payee, specifikationsnummer, cash pay, benefits, preliminary tax and flags) to Skatteverket's /kontrollera and answers its kontrollsvar. Skatteverket saves nothing; the only local write is the regulator audit row. Uses the calling user's own Skatteverket connection. Live call, not cached.",
    use_when="Checking a hand-built or externally generated individuppgift before filing it.",
    do_not_use_for="Filing, or salary runs booked in Fortknox (the AGI submission flow builds and validates their individuppgifter).",
    pitfalls=(
      _CONNECTION_PITFALL,
      "betalningsmottagarId is the payee's personnummer (12 digits): it is sent to Skatteverket and not stored by Fortknox beyond the audit row's metadata.",
      "forstaAnstalld and vaxaStod (FK062/FK063) exist only through redovisningsPeriod 202512 and are mutually exclusive. Setting either for 202601 or later answers 400 VALIDATION_ERROR: växa-stöd is now a refund applied for after filing (Lag 2025:1334), and the individuppgift carries the full avgifter.",
      "A payload that breaks the v1.7 schema answers 400 VALIDATION_ERROR before anything reaches Skatteverket.",
    ),
    example={
      "request": {
        "agRegistreradId": "165560000167",
        "redovisningsPeriod": "202609",
        "betalningsmottagarId": "19800101XXXX",
        "specifikationsnummer": 1,
        "kontantErsattningUlagAG": 35000,
        "avdrPrelSkatt": 8200,
      },
      "response": {"data": {"uppgift": "individuppgift", "status": "OK", "fel": []}, "meta": _META},
    },
  ),
  input=AGIKontrolleraIUSchema,
  output=KontrollsvarOutput,
  error_codes=_SKV_ERROR_CODES,
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/skatteverket/agi/validate-individuppgift"),
  run=_validate_individuppgift,
)

SKATTEKONTO_SYNC = Operation(
  id="skattekonto.sync",
  kind="write",
  scope="transactions:write",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Fetch the skattekonto from Skatteverket now instead of waiting for the hourly sync.",
    description="Reads the company's skattekonto saldo and transactions (booked and upcoming) from Skatteverket and stores them, then refreshes the booking proposals and the reconciliation snapshot. Books nothing: booking skattekonto rows is a separate step. Read-only on Skatteverket's side. Runs on the company's connection (any member's BankID connection, or a verified läsombud grant). Idempotent. Dry-runnable: the dry run checks the connection locally and never calls Skatteverket.",
    use_when="A payment to or from the skattekonto was just made and the reconciliation or the booking proposals should see it now.",
    do_not_use_for="Booking skattekonto rows, or importing a skattekonto file (POST /imports/skattekonto-file).",
    pitfalls=(
      _CONNECTION_PITFALL,
      "The Skatteverket capability is required: 403 SKATTEVERKET_CAPABILITY_BLOCKED otherwise.",
      "Skatteverket only returns roughly the last 555 days; older history comes from a skattekonto file import.",
    ),
    example={
      "response": {
        "data": {"booked": 3, "upcoming": 1, "skipped": 0, "saldo_skatteverket": -1240, "saldo_kronofogden": 0, "synced_at": "2026-09-26T08:00:00.000Z"},
        "meta": _META,
      },
    },
  ),
  input=NoInput,
  output=SkattekontoSyncOutput,
  error_codes=_SKV_ERROR_CODES,
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/skattekonto/sync"),
  run=_sync,
)

SKATTEVERKET_HELPER_OPERATIONS = (SKATTEVERKET_AGI_VALIDATE_HUVUDUPPGIFT, SKATTEVERKET_AGI_VALIDATE_INDIVIDUPPGIFT, SKATTEKONTO_SYNC)
