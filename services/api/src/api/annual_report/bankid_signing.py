"""The board signs the årsredovisning with BankID (src/lib/bokslut/arsredovisning/bankid-signing.ts; ÅRL 2 kap. 7 §: an electronic
årsredovisning is signed with an avancerad elektronisk underskrift). A signing request (api.signing) over the version's
e-signing copy, one signer per bound slot: each BankID signature fills its slot in the same transaction
(record_signing_signature), and the last one moves the version to signed by the existing trigger. Bolagsverket never receives
the board's signatures: the iXBRL carries names, roles and the per-signer dates read from the slots, and the company keeps the
signed original (the evidence package in the archive, BFL 7 kap).

Rules:
  - One track per version: a version some slot of which carries evidence of a signature made elsewhere (paper, another
    e-signature service) is not sent for BankID signing, and a slot covered by a BankID request takes no evidence recorded by
    hand (Bolagsverket has not said a mixed paper and electronic original is allowed).
  - The signer's BankID name must match the slot's name (Bolagsverket kod 1171 checks the names against the register on the
    signing day): signing's subjects.ts.
  - The fastställelseintyg is signed at Bolagsverket after the årsstämma, never here.
  - The revisor's slot is not part of the board's request: the revisor makes the påteckning (ABL 9 kap. 28 §) once the
    revisionsberättelse is given, weeks after the board signed and on what the revisor decided, so it is recorded on its own
    (evidence by hand) and never counts towards the board's track."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report import file_service, repository
from api.annual_report.workflow_schemas import is_auditor_role
from api.bookkeeping import document_service
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.closing.repository import fiscal_period_or_raise
from api.models.closing import ArsredovisningSignatureRequest
from api.signing import requests as signing


class ArsredovisningSignerInput(TypedDict):
  # The bound slot (arsredovisning_signature_requests.id) this signer fills.
  signature_id: str
  email: str | None
  # A member of the company: they can sign in the app.
  user_id: str | None
  # The app's dialog only: locks the slot to this person's BankID.
  personal_number: str | None


class RequestSignaturesInput(TypedDict):
  fiscal_period_id: str
  version_id: str
  signers: Sequence[ArsredovisningSignerInput]
  message: str | None
  expires_in_days: int | None
  # None: mail the signers who have an address.
  send_email: bool | None
  created_via: Literal["app", "api", "mcp"]


@dataclass(frozen=True)
class _Signable:
  """A version its board can be asked to sign: the board's slots, oldest first, and its open requests past their expiry."""

  slots: list[ArsredovisningSignatureRequest]
  title: str
  expired_open: list[UUID]


type _Pairs = list[tuple[ArsredovisningSignatureRequest, Mapping[str, Any]]]


async def slot_covered_by_bankid_signing(session: AsyncSession, company_id: UUID, signature_id: UUID) -> bool:
  """Whether a slot is covered by a BankID request that is open or that someone has signed."""
  statuses = await repository.bankid_signer_statuses(session, company_id, signature_id)
  return any(signer == "signed" or request == "open" for signer, request in statuses)


async def cancel_signing_for_superseded_versions(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> None:
  """Open requests on versions a re-lock superseded can no longer be signed: they are cancelled."""
  await repository.cancel_signing_of_superseded_versions(session, company_id, fiscal_period_id)


def _refused(code: str, details: Any = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details)


async def _check_version(ctx: OperationContext, input_: RequestSignaturesInput) -> _Signable | OperationOutcome:
  period_id, version_id = UUID(input_["fiscal_period_id"]), UUID(input_["version_id"])
  status = await repository.version_status(ctx.session, ctx.company_id, period_id, version_id)
  if status is None:
    return _refused("NOT_FOUND")
  if status != "ready_for_signature":
    return _refused("ARSREDOVISNING_VERSION_NOT_SIGNABLE")
  period = await fiscal_period_or_raise(ctx.session, ctx.company_id, period_id)
  if period is None:
    return _refused("PERIOD_NOT_FOUND")

  # The board's slots only: the revisor's påteckning is recorded on its own.
  slots = [slot for slot in await repository.version_signatures(ctx.session, ctx.company_id, period_id, version_id) if not is_auditor_role(slot.role)]
  if not slots:
    return _refused("ARSREDOVISNING_VERSION_NOT_SIGNABLE")
  # One track per version: evidence recorded by hand on any slot keeps the whole version on that track, and a declined slot
  # cannot be signed.
  if any(slot.status == "signed" and slot.signing_method != "bankid" for slot in slots):
    return _refused("ARSREDOVISNING_SIGNING_TRACK_MIXED")
  if any(slot.status == "declined" for slot in slots):
    return _refused("SIGNATURE_INVALID_TRANSITION", {"reason": "declined_slot"})

  # One open request per version. An open request past its expiry no longer signs anything: it is cancelled when the new one is
  # made.
  open_requests = await repository.open_signing_requests(ctx.session, ctx.company_id, version_id)
  now = datetime.now(UTC)
  live = next((request_id for request_id, expires_at in open_requests if expires_at > now), None)
  if live:
    return _refused("SIGNING_REQUEST_ALREADY_OPEN", {"signing_request_id": str(live)})
  title = f"Årsredovisning för räkenskapsåret {period.period_start} till {period.period_end}"
  return _Signable(slots, title, [request_id for request_id, _ in open_requests])


def _pair_signers(slots: Sequence[ArsredovisningSignatureRequest], signers: Sequence[ArsredovisningSignerInput]) -> _Pairs | OperationOutcome:
  """The pending slots, in roster order, each with the signer input that covers it."""
  pending = [slot for slot in slots if slot.status == "pending"]
  by_slot = {signer["signature_id"]: signer for signer in signers}
  if len(by_slot) != len(signers):
    return _refused("SIGNING_SIGNERS_INVALID", {"reason": "duplicate_slot"})
  if by_slot.keys() - {str(slot.id) for slot in pending}:
    return _refused("SIGNING_SIGNERS_INVALID", {"reason": "unknown_slot"})
  if not pending:
    return _refused("ARSREDOVISNING_VERSION_NOT_SIGNABLE")
  # Every pending slot is covered: a slot left out would keep the version from ever being signed. A signer given no address is
  # still a signer (the link is answered for the sender to hand over).
  return [(slot, by_slot.get(str(slot.id)) or {}) for slot in pending]


def _signers(pairs: _Pairs) -> list[signing.SignerInput]:
  return [
    {
      "name": slot.signer_name,
      "role_label": slot.role,
      "email": signer.get("email"),
      "user_id": signer.get("user_id"),
      "personal_number": signer.get("personal_number"),
      "annual_report_signature_id": str(slot.id),
    }
    for slot, signer in pairs
  ]


async def request_arsredovisning_signatures(ctx: OperationContext, input_: RequestSignaturesInput, *, dry_run: bool) -> OperationOutcome:
  """Send a locked årsredovisning version to its board for BankID signing: the e-signing copy is rendered once and archived, and a
  signing request covers every pending slot. A dry run renders and stores nothing."""
  if refusal := await signing.signing_start_refusal(ctx.session, ctx.company_id, arsredovisning=True):
    return _refused(refusal)
  checked = await _check_version(ctx, input_)
  if isinstance(checked, OperationOutcome):
    return checked
  pairs = _pair_signers(checked.slots, input_["signers"])
  if isinstance(pairs, OperationOutcome):
    return pairs

  if dry_run:
    # The e-signing copy does not exist before the real call: the preview checks the signers and answers the slots they fill.
    signers = await signing.check_signers(ctx.session, ctx.company_id, _signers(pairs), same_person_may_sign_twice=True)
    if not signers.ok:
      return signers
    send_email = input_["send_email"] is not False
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "fiscal_period_id": input_["fiscal_period_id"],
        "annual_report_version_id": input_["version_id"],
        "title": checked.title,
        "signers": [
          {
            "signature_id": str(slot.id),
            "name": slot.signer_name,
            "role": slot.role,
            "email": signer.get("email"),
            "email_will_be_sent": send_email and bool(signer.get("email")),
          }
          for slot, signer in pairs
        ],
        "urls": None,
      },
    )

  if checked.expired_open:
    await repository.cancel_open_signing_requests(ctx.session, ctx.company_id, checked.expired_open)
  pdf = await file_service.get_arsredovisning_e_signing_pdf(ctx, input_["fiscal_period_id"], input_["version_id"])
  if not pdf.ok:
    return pdf
  archived = await document_service.upload_document(
    ctx.session,
    ctx.user_id,
    ctx.company_id,
    {"name": pdf.data["filename"], "buffer": pdf.data["bytes"], "type": "application/pdf"},
    {"upload_source": "system", "extractionOwner": "none"},
  )
  return await signing.create_signing_request(
    ctx,
    {
      "document_id": str(archived["id"]),
      "title": checked.title,
      "message": input_["message"],
      "expires_in_days": input_["expires_in_days"],
      "send_email": input_["send_email"],
      "created_via": input_["created_via"],
      "annual_report_version_id": input_["version_id"],
      "signers": _signers(pairs),
    },
  )
