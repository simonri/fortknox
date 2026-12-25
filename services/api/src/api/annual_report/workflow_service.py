"""What a user can do to a räkenskapsår's årsredovisning before it is filed (src/lib/bokslut/arsredovisning/workflow-service.ts): edit
the narrative texts, answer the compliance profile, freeze a version (a draft snapshot or the version that gets signed), and keep the
signer roster (add, record a signature or a decline, remove an unbound slot). One implementation behind the dashboard routes and the
v1 and MCP operations, so every door applies the same rules:

- The period must belong to the company.
- The narrative is document text (ÅRL 6 kap.), not räkenskapsinformation, so it stays editable after the period is closed, and freezes
  only once a Bolagsverket submission for the period is registrerad. A save clears the narrative confirmation.
- A version is only created from a complete, import-free read of the books (with_sie_period_read) whose statements tie. Finalize also
  needs every signing-stage check green, and binds the signer roster to the version. A caller may pin the content hash it reviewed
  (expected_content_hash): the MCP stage pins the hash its preview showed, so an approval never freezes content the approver did not
  see.
- Signatures are data records (who signed the paper original or the e-signature, where the evidence is kept), never BankID: one
  pending unbound slot per role and name, a signature only on a ready_for_signature version and dated between its finalization and
  today, transitions only from pending, and only unbound slots are removable.

Filing with Bolagsverket (BankID-signed fastställelseintyg) is not here.

Every input is what its schema in schemas.py parsed, as zod_output gives it: only the fields sent. A dry run reads, checks and answers
a preview; it writes nothing (no SIE read lease either). It is also the MCP staging preview. The data and previews are JSON values."""

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError

from api.annual_report import repository
from api.annual_report.bankid_signing import cancel_signing_for_superseded_versions, slot_covered_by_bankid_signing
from api.annual_report.capabilities import get_annual_report_capabilities
from api.annual_report.compliance_types import CanonicalAnnualReport
from api.annual_report.k2_fixed_asset_note import merge_fixed_asset_note_rows
from api.annual_report.narrative_service import NarrativeRow, save_merged_narrative, upsert_narrative
from api.annual_report.profile_service import get_annual_report_profile, upsert_annual_report_profile
from api.annual_report.signature_service import Pateckning, SigningMethod, create_signature_request, list_signature_requests, mark_signature_signed
from api.annual_report.version_service import annual_report_content_hash, create_annual_report_version, has_statement_integrity_errors
from api.annual_report.workflow_schemas import is_auditor_role
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_error_message
from api.closing import service as closing
from api.closing.rows import column_values
from api.common.dates import today_iso_stockholm
from api.common.js_json import to_js_value
from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.companies.accounting_framework import get_fiscal_period_framework
from api.sie import service as sie

type Input = Mapping[str, Any]

_PERIOD_NOT_FOUND = OperationOutcome(ok=False, code="PERIOD_NOT_FOUND")


def _refused(code: str, details: Any = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details)


def _preview(preview: dict[str, Any]) -> OperationOutcome:
  return OperationOutcome(ok=True, dry_run=True, preview=to_js_value(preview))


def _done(data: Any, *, created: bool | None = None) -> OperationOutcome:
  return OperationOutcome(ok=True, data=to_js_value(data), created=created)


def _failed(error: Exception) -> OperationOutcome:
  if isinstance(error, PortStub):
    raise error
  # The report builder raises 'Fiscal period not found' for a missing or foreign period.
  if re.search("fiscal period not found", str(error), re.IGNORECASE):
    return _PERIOD_NOT_FOUND
  return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error)


# ── Narrative ────────────────────────────────────────────────────────────────────────────────────────────────

_KEYED_FIELDS = ("disclosure_answers", "equity_movement_overrides")


def _merge_keyed(stored: Mapping[str, Any] | None, sent: Mapping[str, Any]) -> dict[str, Any]:
  """The K3 disclosure answers and the equity classifications are maps that several doors edit one entry at a time (an agent answers
  one question): only the keys sent change, None removes one, the rest stay."""
  return {key: value for key, value in {**(stored or {}), **sent}.items() if value is not None}


def _with_merged_keyed_fields(stored: NarrativeRow | None, input_: Input) -> dict[str, Any]:
  """What a save writes: the fields it sends, its keyed fields merged into the stored ones."""
  held = stored or {}
  fields = dict(input_)
  for name in _KEYED_FIELDS:
    if name in input_:
      fields[name] = _merge_keyed(held.get(name), input_[name])
  if "fixed_asset_note_rows" in input_:
    fields["fixed_asset_note_rows"] = merge_fixed_asset_note_rows(held.get("fixed_asset_note_rows"), input_["fixed_asset_note_rows"])
  return fields


async def _save_narrative(ctx: OperationContext, fiscal_period_id: UUID, input_: Input) -> NarrativeRow | None:
  """A save of a keyed field merges into the stored one, so it only lands on the row the merge was made from: two overlapping saves
  cannot drop each other's keys. A save without one reads nothing. None when the merge never landed."""
  if not any(name in input_ for name in (*_KEYED_FIELDS, "fixed_asset_note_rows")):
    return await upsert_narrative(ctx.session, ctx.company_id, ctx.user_id, fiscal_period_id, input_)
  return await save_merged_narrative(ctx.session, ctx.company_id, ctx.user_id, fiscal_period_id, lambda stored: _with_merged_keyed_fields(stored, input_))


def _states_fixed_asset_note_rows(rows: Mapping[str, Mapping[str, Any] | None] | None) -> bool:
  """Whether a save states at least one row of the K2 anläggningstillgångar note (clearing states nothing)."""
  return any(amount for post in (rows or {}).values() for amount in (post or {}).values())


async def update_arsredovisning_narrative(ctx: OperationContext, fiscal_period_id: str, input_: Input, *, dry_run: bool) -> OperationOutcome:
  """An OperationOutcome whose data is the saved narrative."""
  try:
    period = UUID(fiscal_period_id)
    if not await repository.period_exists(ctx.session, ctx.company_id, period):
      return _PERIOD_NOT_FOUND
    # Only 'registrerad' freezes the text. 'avslutad' (closed WITHOUT registration, e.g. withdrawn or rejected) stays editable: a
    # refiling needs amendable narrative text.
    if await repository.has_registered_submission(ctx.session, ctx.company_id, period):
      return _refused("ARSREDOVISNING_REGISTERED")

    # The stated rows belong to the K2 note. Under K3 the note is the register's per category and nothing reads them, so stating
    # one is refused instead of being accepted and ignored.
    if _states_fixed_asset_note_rows(input_.get("fixed_asset_note_rows")):
      if (await get_fiscal_period_framework(ctx.session, ctx.company_id, period)).framework == "k3":
        return OperationOutcome(
          ok=False,
          code="VALIDATION_ERROR",
          details={"field": "fixed_asset_note_rows", "reason": "k2_only"},
          message_sv=(
            "Raderna i fixed_asset_note_rows hör till K2-noten om anläggningstillgångar. Räkenskapsåret redovisas enligt K3, där noten "
            + "hämtas ur anläggningsregistret."
          ),
          message_en=(
            "The rows in fixed_asset_note_rows belong to the K2 note on fixed assets. This fiscal year is reported under K3, where the "
            + "note comes from the asset register."
          ),
        )

    if dry_run:
      return _preview({"fiscal_period_id": fiscal_period_id, "fields": list(input_), "changes": input_, "clears_narrative_confirmation": True})

    narrative = await _save_narrative(ctx, period, input_)
    # Another save landed before every attempt: nothing was written.
    if narrative is None:
      return _refused("CONFLICT")
    await repository.clear_narrative_confirmation(ctx.session, ctx.company_id, period)
    return _done(narrative)
  except Exception as error:
    return _failed(error)


# ── Compliance profile ───────────────────────────────────────────────────────────────────────────────────────

_CONFIRMATIONS = {
  "narrative_confirmed": "narrative_confirmed_at",
  "k2_assessment_confirmed": "k2_assessment_confirmed_at",
  "signer_roster_confirmed": "signer_roster_confirmed_at",
}


def compliance_response_data(model: CanonicalAnnualReport) -> dict[str, Any]:
  management_report = model["report"]["forvaltningsberattelse"]
  response: dict[str, Any] = to_js_value(
    {
      "profile": model["profile"],
      "disclosures": model["disclosures"],
      "eligibility": model["eligibility"],
      "validation": model["validation"],
      "capabilities": get_annual_report_capabilities(model["entity_type"], model["report"]["accounting_framework"], model["eligibility"]),
      "report_summary": {
        "proposed_dividend": management_report["proposed_dividend"],
        "distributable_equity": management_report["resultatdisposition_amounts"]["total"],
      },
    }
  )
  return response


async def update_arsredovisning_compliance(ctx: OperationContext, fiscal_period_id: str, input_: Input, *, dry_run: bool) -> OperationOutcome:
  """An OperationOutcome whose data is compliance_response_data."""
  try:
    period = UUID(fiscal_period_id)
    if not await repository.period_exists(ctx.session, ctx.company_id, period):
      return _PERIOD_NOT_FOUND
    if dry_run:
      clears = {"clears": ["parent_group_size", "prepares_consolidated_accounts"]} if input_.get("is_parent_company") is False else {}
      return _preview({"fiscal_period_id": fiscal_period_id, "fields": list(input_), "changes": input_, **clears})

    now = to_js_value(datetime.now(UTC))
    answers = {name: value for name, value in input_.items() if name not in _CONFIRMATIONS}
    answers |= {column: now if input_[name] else None for name, column in _CONFIRMATIONS.items() if name in input_}
    await upsert_annual_report_profile(ctx.session, ctx.company_id, ctx.user_id, period, answers)
    model = await closing.build_canonical_annual_report(ctx.session, ctx.company_id, fiscal_period_id, stage="draft", include_ixbrl=False)
    return _done(compliance_response_data(model))
  except Exception as error:
    return _failed(error)


# ── Versions ─────────────────────────────────────────────────────────────────────────────────────────────────


async def create_arsredovisning_version(
  ctx: OperationContext, fiscal_period_id: str, input_: Input, *, dry_run: bool, expected_content_hash: str | None = None
) -> OperationOutcome:
  """An OperationOutcome whose data is the created version. `expected_content_hash`: the content hash the caller reviewed; the version
  is refused when the report no longer hashes to it."""
  try:
    period = UUID(fiscal_period_id)
    if not await repository.period_exists(ctx.session, ctx.company_id, period):
      return _PERIOD_NOT_FOUND
    finalize = input_["action"] == "finalize"
    signer = input_.get("certificate_signer")

    async def build() -> CanonicalAnnualReport:
      return await closing.build_canonical_annual_report(
        ctx.session, ctx.company_id, fiscal_period_id, stage="signing" if finalize else "draft", undertecknare=signer
      )

    # Verify the complete live read before persisting anything immutable. A later import cannot change this captured model: version
    # creation and signature preparation never re-read its balances. The dry run reads without the lease (acquiring it writes).
    model = await build() if dry_run else await sie.with_sie_period_read(ctx.session, ctx.company_id, "report_export", build)
    validation = model["validation"]
    if has_statement_integrity_errors(model) or (finalize and not validation["ok"]):
      return _refused("ARSREDOVISNING_INCOMPLETE", to_js_value(validation))

    if dry_run or expected_content_hash:
      content_hash = annual_report_content_hash(model)
      if expected_content_hash and content_hash != expected_content_hash:
        return _refused("ARSREDOVISNING_CONTENT_CHANGED", {"expected_content_hash": expected_content_hash, "content_hash": content_hash})
      if dry_run:
        return _preview(
          {
            "fiscal_period_id": fiscal_period_id,
            "action": input_["action"],
            "status_after": "ready_for_signature" if finalize else "draft",
            "framework": model["report"]["accounting_framework"],
            "content_hash": content_hash,
            "validation": {
              "stage": validation["stage"],
              "ok": validation["ok"],
              "error_count": validation["error_count"],
              "warning_count": validation["warning_count"],
            },
            "digital_filing_eligible": model["eligibility"]["digital_filing_eligible"],
            "signer_count": len(model["report"]["signatures"]),
            **({"certificate_signer_role": signer["role"]} if signer else {}),
          }
        )

    version = await create_annual_report_version(ctx.session, ctx.user_id, model, finalize=finalize)
    # A re-lock supersedes the previous version: its open BankID signing can no longer be recorded, so it is cancelled (signatures
    # made stay).
    if finalize:
      try:
        await cancel_signing_for_superseded_versions(ctx.session, ctx.company_id, period)
      except DBAPIError as error:
        ctx.log.warning("open BankID signing of a superseded version not cancelled", message=pg_error_message(error))
    return _done(version, created=True)
  except Exception as error:
    return _failed(error)


# ── Signer roster and signatures ─────────────────────────────────────────────────────────────────────────────


async def list_arsredovisning_signatories(ctx: OperationContext, fiscal_period_id: str) -> OperationOutcome:
  """An OperationOutcome whose data is a list of SignatureRequest."""
  try:
    period = UUID(fiscal_period_id)
    if not await repository.period_exists(ctx.session, ctx.company_id, period):
      return _PERIOD_NOT_FOUND
    return _done(await list_signature_requests(ctx.session, ctx.company_id, period))
  except Exception as error:
    return _failed(error)


async def add_arsredovisning_signatory(ctx: OperationContext, fiscal_period_id: str, input_: Input, *, dry_run: bool) -> OperationOutcome:
  """An OperationOutcome whose data is the new SignatureRequest."""
  try:
    period, role, signer_name = UUID(fiscal_period_id), input_["role"], input_["signer_name"]
    if not await repository.period_exists(ctx.session, ctx.company_id, period):
      return _PERIOD_NOT_FOUND
    if await repository.is_on_roster(ctx.session, ctx.company_id, period, js_trim(role), js_trim(signer_name)):
      return _refused("ARSREDOVISNING_SIGNER_ALREADY_EXISTS")
    if dry_run:
      return _preview(
        {
          "fiscal_period_id": fiscal_period_id,
          "role": role,
          "signer_name": signer_name,
          # The roster trigger clears signer_roster_confirmed_at on any change.
          "clears_signer_roster_confirmation": True,
        }
      )
    slot = await create_signature_request(ctx.session, ctx.company_id, ctx.user_id, period, role=role, signer_name=signer_name)
    return _done(slot, created=True)
  except Exception as error:
    return _failed(error)


def _is_paper(method: str | None) -> bool:
  """An årsredovisning is signed on paper or electronically (ÅRL 2 kap. 5 och 7 §§)."""
  return method == "paper_original"


_PATECKNING_SLOT_COLUMNS = ("role", "status", "signing_method", "pateckning_opinion", "pateckning_firm_name")


async def _pateckning_gate(ctx: OperationContext, fiscal_period_id: UUID, version_id: UUID, signing_method: str) -> Pateckning | OperationOutcome:
  """The facts the revisor's påteckning freezes on this version, or why it may not be recorded. The påteckning is the revisor's
  hänvisning to the revisionsberättelse on the årsredovisning the board signed (ABL 9 kap. 28 §; 8 kap. 32 § lagen (2018:672) om
  ekonomiska föreningar), so:

  - Every board slot of the version is signed first: the hänvisning is to a revisionsberättelse on the signed årsredovisning.
  - It is made in the board's medium. An årsredovisning is drawn up either in vanlig läsbar form or in elektronisk form, and in
    electronic form it is signed with an avancerad elektronisk underskrift (ÅRL 2 kap. 5 §, 7 § andra stycket): a paper påteckning
    cannot sit on a document the board signed electronically (BankID or another e-signature), nor an electronic one on a paper
    original.
  - The revisionsberättelse's opinion is answered on the profile. It and the revisionsbolag are frozen on the revisor's slot with the
    påteckning, so a signed or filed version keeps rendering the påteckning it was given (BFL 7 kap. 1 §), whatever the profile says
    later."""
  slots = [
    column_values(slot, _PATECKNING_SLOT_COLUMNS) for slot in await repository.version_signatures(ctx.session, ctx.company_id, fiscal_period_id, version_id)
  ]
  board = [slot for slot in slots if not is_auditor_role(slot["role"])]
  if not board or any(slot["status"] != "signed" for slot in board):
    return _refused("ARSREDOVISNING_PATECKNING_BEFORE_BOARD")
  if any(_is_paper(slot["signing_method"]) != _is_paper(signing_method) for slot in board):
    return _refused("ARSREDOVISNING_PATECKNING_MEDIUM_MIXED")
  # Several revisors give one joint revisionsberättelse (ABL 9 kap. 28 a §): a later revisor's påteckning carries what the first one
  # froze.
  for slot in slots:
    if is_auditor_role(slot["role"]) and slot["status"] == "signed" and slot["pateckning_opinion"]:
      return Pateckning(slot["pateckning_opinion"], slot["pateckning_firm_name"])
  profile = await get_annual_report_profile(ctx.session, ctx.company_id, fiscal_period_id)
  if not profile["auditor_opinion"]:
    return _refused("ARSREDOVISNING_PATECKNING_OPINION_MISSING")
  return Pateckning(profile["auditor_opinion"], js_trim(profile["auditor_firm_name"] or "") or None)


def _is_signature_date_allowed(signed_at: datetime, finalized_at: datetime) -> bool:
  return today_iso_stockholm(finalized_at) <= today_iso_stockholm(signed_at) <= today_iso_stockholm()


async def record_arsredovisning_signature(ctx: OperationContext, fiscal_period_id: str, signature_id: str, input_: Input, *, dry_run: bool) -> OperationOutcome:
  """pending -> signed (evidence of a paper original or an e-signature made outside the product) or pending -> declined. Every write is
  scoped by id, company, the path's period and status 'pending', so a signed or declined row cannot be flipped back and a slot of
  another period cannot be reached. The data is the changed SignatureRequest."""
  try:
    # 'bankid' is the evidence our own BankID signing writes; nobody types it. A BankID signature made in another service is an
    # advanced e-signature.
    if input_["status"] == "signed" and input_["signing_method"] == "bankid":
      return _refused("SIGNING_METHOD_RESERVED")
    period, slot_id = UUID(fiscal_period_id), UUID(signature_id)
    # One track per version: a slot a BankID request covers takes no evidence, and no decline, recorded by hand.
    if await slot_covered_by_bankid_signing(ctx.session, ctx.company_id, slot_id):
      return _refused("ARSREDOVISNING_SIGNING_TRACK_MIXED")
    if input_["status"] == "signed":
      return await _record_signed(ctx, period, slot_id, input_, dry_run=dry_run)
    if dry_run:
      if await repository.signature_request(ctx.session, ctx.company_id, period, slot_id) is None:
        return _refused("SIGNATURE_INVALID_TRANSITION")
      return _preview({"signature_id": signature_id, "fiscal_period_id": fiscal_period_id, "status_after": "declined"})
    declined = await repository.decline_pending_request(ctx.session, ctx.company_id, period, slot_id)
    # No row matched: it does not exist, belongs to another company or period, or is already signed or declined. An invalid
    # transition, not "missing".
    return _done(column_values(declined)) if declined else _refused("SIGNATURE_INVALID_TRANSITION")
  except Exception as error:
    return _failed(error)


async def _record_signed(ctx: OperationContext, fiscal_period_id: UUID, slot_id: UUID, input_: Input, *, dry_run: bool) -> OperationOutcome:
  version_id = UUID(input_["annual_report_version_id"])
  signing_method: SigningMethod = input_["signing_method"]
  version = await repository.version(ctx.session, ctx.company_id, fiscal_period_id, version_id)
  if version is None or version.status != "ready_for_signature" or version.finalized_at is None:
    return _refused("ARSREDOVISNING_VERSION_NOT_SIGNABLE")
  slot = await repository.signature_request(ctx.session, ctx.company_id, fiscal_period_id, slot_id)

  # A version that carries a BankID signature stays on that track, also after its signing request was cancelled. The revisor's
  # påteckning is not on the board's BankID request: it is recorded by hand, in the board's medium (_pateckning_gate).
  auditor = slot is not None and is_auditor_role(slot.role)
  if not auditor and await repository.has_bankid_signature(ctx.session, ctx.company_id, version_id):
    return _refused("ARSREDOVISNING_SIGNING_TRACK_MIXED")
  if slot is None or slot.annual_report_version_id not in (None, version_id):
    return _refused("SIGNATURE_INVALID_TRANSITION")
  signed_at = input_.get("signed_at") or to_js_value(datetime.now(UTC))
  if not _is_signature_date_allowed(datetime.fromisoformat(signed_at), version.finalized_at):
    return _refused("ARSREDOVISNING_SIGNATURE_DATE_INVALID")
  pateckning: Pateckning | None = None
  if auditor:
    gate = await _pateckning_gate(ctx, fiscal_period_id, version_id, signing_method)
    if isinstance(gate, OperationOutcome):
      return gate
    pateckning = gate
  if dry_run:
    return _preview(
      {
        "signature_id": slot_id,
        "fiscal_period_id": fiscal_period_id,
        "status_after": "signed",
        "annual_report_version_id": version_id,
        "signing_method": signing_method,
        "evidence_reference": input_["evidence_reference"],
        "signed_at": signed_at,
        **({"pateckning_opinion": pateckning.opinion, "pateckning_firm_name": pateckning.firm_name} if pateckning else {}),
      }
    )
  signed = await mark_signature_signed(
    ctx.session,
    ctx.company_id,
    slot_id,
    fiscal_period_id=fiscal_period_id,
    annual_report_version_id=version_id,
    signing_method=signing_method,
    evidence_reference=input_["evidence_reference"],
    evidence_recorded_by=ctx.user_id,
    signed_at=datetime.fromisoformat(signed_at),
    pateckning=pateckning,
  )
  return _done(signed)


async def remove_arsredovisning_signatory(ctx: OperationContext, fiscal_period_id: str, signature_id: str, *, dry_run: bool) -> OperationOutcome:
  """Remove a pending signer slot that no version has bound yet."""
  try:
    period, slot_id = UUID(fiscal_period_id), UUID(signature_id)
    if dry_run:
      slot = await repository.signature_request(ctx.session, ctx.company_id, period, slot_id)
      if slot is None or slot.annual_report_version_id is not None:
        return _refused("ARSREDOVISNING_SIGNER_ROSTER_LOCKED")
      return _preview({"signature_id": signature_id, "fiscal_period_id": fiscal_period_id, "clears_signer_roster_confirmation": True})
    if not await repository.delete_roster_request(ctx.session, ctx.company_id, period, slot_id):
      return _refused("ARSREDOVISNING_SIGNER_ROSTER_LOCKED")
    return _done({"signature_id": signature_id, "deleted": True})
  except Exception as error:
    return _failed(error)
