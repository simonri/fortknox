# ruff: noqa: E501 (the operations' prose, verbatim)
"""Årsredovisning (annual report) workflow operations (port of src/lib/operations/arsredovisning.ts): the narrative texts, the
compliance profile answers, freezing a version for signing, the signer roster and recorded signatures, and the iXBRL pre-flight. The
rules live in api.annual_report.workflow_service and file_service, shared with the dashboard's
/bookkeeping/fiscal-periods/{id}/arsredovisning routes.

The PDF and the iXBRL (XHTML) document are v1-only file routes: an MCP read never answers file bytes. The hand-written MCP reads
(gnubok_preview_arsredovisning, gnubok_validate_arsredovisning, gnubok_list_arsredovisning_versions and
gnubok_get_arsredovisning_filing_status) are not duplicated here: gnubok_validate_arsredovisning_ixbrl runs Bolagsverket's kontrollera
rules on the generated document, which is a different check.

The board's BankID signing: arsredovisning.request-signatures sends a locked version to its signers (the MCP door stages it); each
board member signs in person, and their signature fills their slot. No door here signs.

No MCP binding, on purpose:
- arsredovisning.record-signature: it records that a named board member signed the legal document; a person, not an agent, attests that;
- arsredovisning.remove-signatory: roster housekeeping, reachable over v1.

Deliberately not here: filing with Bolagsverket. The fastställelseintyg is signed with BankID by a board member at Bolagsverket, which
stays a dashboard-only flow (api.company_lookup.bolagsverket).
"""

from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field

from api.annual_report import bankid_signing, file_service, workflow_service
from api.annual_report.ixbrl.k3_release import k3_ixbrl_enabled
from api.annual_report.schemas import ComplianceUpdateSchema, NarrativeUpdateSchema, SignatoryCreateSchema, SignatureSignedSchema, VersionCreateSchema
from api.common.zod import (
  OMIT,
  RefineCtx,
  ZBool,
  ZCoerceNumber,
  ZInt,
  ZNumber,
  ZodModel,
  ZString,
  ZTrue,
  email,
  gte,
  iso_datetime,
  js_trim,
  lte,
  max_len,
  regex,
  safe_parse,
  trim,
  uuid,
  zod_refine,
)
from api.operations.books import books_context, books_outcome
from api.operations.signing_requests import SigningRequestCreatedOutput
from api.operations.types import (
  Fields,
  Operation,
  OperationContext,
  OperationDocs,
  OperationHttpBinding,
  OperationMcpBinding,
  OperationOutcome,
  OperationStage,
  StageTitle,
)

_BASE = "/api/v1/companies/:companyId/fiscal-periods/:id/arsredovisning"

type _Uuid = Annotated[ZString, uuid()]
type _Email = Annotated[ZString, trim(), email(), max_len(254)]
type _Loose = dict[str, Any]
type _SigningMethod = Literal["paper_original", "advanced_e_signature", "bankid", "bolagsverket"]


# ── Inputs ───────────────────────────────────────────────────────────────────────────────────────────────────


class FiscalPeriodInput(ZodModel):
  fiscal_period_id: _Uuid = Field(description="The fiscal period (räkenskapsår) id, from GET /fiscal-periods.")


class SignatureSlotInput(FiscalPeriodInput):
  signature_id: _Uuid = Field(description="The signer slot id (signature_id from GET .../arsredovisning/signatures).")


class _ChangesSomething(FiscalPeriodInput):
  @zod_refine
  def _sends_a_field(self) -> None:
    ctx = RefineCtx()
    if not self.model_fields_set - {"fiscal_period_id"}:
      ctx.add("Send at least one field to update.")
    ctx.done()


# The workflow's own bodies with the path's period. FiscalPeriodInput is last, so the period is the first field.
class UpdateNarrativeInput(NarrativeUpdateSchema, _ChangesSomething):
  model_config = ConfigDict(extra="forbid")


class UpdateComplianceInput(ComplianceUpdateSchema, _ChangesSomething):
  model_config = ConfigDict(extra="forbid")


class CreateVersionInput(VersionCreateSchema, FiscalPeriodInput):
  model_config = ConfigDict(extra="forbid")

  expected_content_hash: Annotated[ZString, regex(r"^[0-9a-f]{64}$")] = Field(
    OMIT, description="The content_hash a dry run answered; the version is refused when the content no longer matches."
  )


class AddSignatoryInput(SignatoryCreateSchema, FiscalPeriodInput):
  pass


_SIGNED_FIELDS = ("annual_report_version_id", "signing_method", "evidence_reference", "signed_at")


class RecordSignatureInput(SignatureSlotInput):
  model_config = ConfigDict(extra="forbid")

  status: Literal["signed", "declined"]
  annual_report_version_id: _Uuid = Field(OMIT, description="Required for signed: the ready_for_signature version.")
  signing_method: Literal["paper_original", "advanced_e_signature", "bankid"] = Field(OMIT, description="Required for signed.")
  evidence_reference: ZString = Field(OMIT, description="Required for signed: archive:<ref>, document:<id> or receipt:<ref>.")
  signed_at: Annotated[ZString, iso_datetime()] = Field(OMIT, description="signed only: ISO timestamp, defaults to now.")

  @zod_refine
  def _signed_contract(self) -> None:
    """One rule set for both doors: the dashboard's signed contract."""
    ctx = RefineCtx()
    sent = {name: getattr(self, name) for name in _SIGNED_FIELDS if name in self.model_fields_set}
    if self.status == "signed":
      parsed = safe_parse(SignatureSignedSchema, {"status": "signed", **sent})
      for issue in parsed.error.issues if parsed.error else []:
        ctx.add(issue.message, issue.path)
    else:
      for name in sent:
        ctx.add("Only for status signed.", [name])
    ctx.done()


class BoardSignerInput(ZodModel):
  model_config = ConfigDict(extra="forbid")

  signature_id: _Uuid = Field(description="The signer slot id (signature_id from GET .../arsredovisning/signatures).")
  email: _Email | None = Field(
    None, description="Where the board member gets their link. Without one, the answer carries the link for you to hand over."
  )
  user_id: _Uuid | None = Field(None, description="The board member is a member of the company: they can sign in the app, locked to their own BankID.")


class RequestSignaturesInput(FiscalPeriodInput):
  model_config = ConfigDict(extra="forbid")

  version_id: _Uuid = Field(description="The ready_for_signature version (annual_report_version_id).")
  signers: Annotated[list[BoardSignerInput], max_len(20)] = Field(description="Per slot: where its link goes. Slots not listed are included without an email.")
  message: Annotated[ZString, max_len(1000)] | None = Field(None, description="A message to the board, shown in the mail and on the page.")
  expires_in_days: Annotated[ZInt, gte(1), lte(90)] | None = Field(None, description="How long the links work. Default 14.")
  send_email: ZBool = Field(OMIT, description="Mail each signer with an email (default true).")


class ValidateIxbrlInput(FiscalPeriodInput):
  version_id: _Uuid = Field(OMIT, description="A frozen version (annual_report_version_id); omit for the live draft.")
  proposed_dividend: Annotated[ZCoerceNumber, gte(0)] = Field(OMIT, description="Live draft only: proposed dividend in whole SEK for the resultatdisposition.")


# ── Answers: qualified ids, no user ids ──────────────────────────────────────────────────────────────────────


class NarrativeOutput(ZodModel):
  model_config = ConfigDict(extra="allow")

  narrative_id: _Uuid
  fiscal_period_id: _Uuid
  description: ZString | None
  important_events: ZString | None
  resultatdisposition: ZString | None
  proposed_dividend: ZNumber | None
  agm_date: ZString | None
  long_term_debt_over_five_years: ZNumber | None
  securities_pledged: ZString | None
  contingent_liabilities: ZString | None
  parent_company_name: ZString | None
  parent_company_org_number: ZString | None
  parent_company_city: ZString | None
  medelantal_anstallda_override: ZInt | None
  agm_disposition_outcome: Literal["proposal_approved", "alternative_decision"] | None
  agm_disposition_decision: ZString | None
  note_overrides: dict[str, ZString]
  omit_kassaflodesanalys: ZBool
  updated_at: ZString


class ReportSummaryOutput(ZodModel):
  proposed_dividend: ZNumber | None
  distributable_equity: ZNumber | None


class ComplianceOutput(ZodModel):
  profile: _Loose = Field(description="The compliance profile answers and confirmation timestamps (annual_report_profile_id, not id).")
  disclosures: _Loose
  eligibility: _Loose = Field(description="K2 eligibility, size classification and digital filing eligibility.")
  validation: _Loose = Field(description="Draft-stage validation: ok, error_count, warning_count, issues.")
  capabilities: _Loose
  report_summary: ReportSummaryOutput


class VersionOutput(ZodModel):
  annual_report_version_id: _Uuid
  version_number: ZInt
  status: Literal["draft", "ready_for_signature", "signed", "filed", "registered", "superseded"]
  framework: ZString
  content_hash: ZString = Field(description="SHA-256 of the frozen content (signature dates excluded).")
  taxonomy_version: ZString | None
  entry_point: ZString | None
  finalized_at: ZString | None
  created_at: ZString


class SignatureOutput(ZodModel):
  signature_id: _Uuid
  fiscal_period_id: _Uuid
  annual_report_version_id: _Uuid | None = Field(description="Null while the slot is on the unbound roster.")
  role: ZString
  signer_name: ZString
  status: Literal["pending", "signed", "declined"]
  signed_at: ZString | None
  signing_method: _SigningMethod | None
  evidence_reference: ZString | None
  evidence_recorded_at: ZString | None
  created_at: ZString


class SignatoriesOutput(ZodModel):
  signatures: list[SignatureOutput]


class RemovedSignatoryOutput(ZodModel):
  signature_id: _Uuid
  deleted: ZTrue


class PreflightIssueOutput(ZodModel):
  code: ZString
  severity: Literal["error", "warn"]
  message: ZString


class PeriodOutput(ZodModel):
  start: ZString
  end: ZString


class IxbrlValidationOutput(ZodModel):
  ok: ZBool
  issues: list[PreflightIssueOutput]
  error_count: ZInt
  warning_count: ZInt
  generated_bytes: ZInt
  entry_point: ZString
  period: PeriodOutput
  annual_report_version_id: ZString | None


def _narrative_out(row: Fields) -> Fields:
  return {"narrative_id": row["id"], **{key: value for key, value in row.items() if key not in ("id", "company_id")}}


def _compliance_out(data: Fields) -> Fields:
  profile = data["profile"]
  answers = {key: value for key, value in profile.items() if key not in ("id", "company_id")}
  return {**data, "profile": {"annual_report_profile_id": profile["id"], **answers}}


def _version_out(row: Fields) -> Fields:
  return {"annual_report_version_id": row["id"], **{name: row.get(name) for name in VersionOutput.model_fields if name != "annual_report_version_id"}}


def _signature_out(row: Fields) -> Fields:
  return {"signature_id": row["id"], **{name: row.get(name) for name in SignatureOutput.model_fields if name != "signature_id"}}


# ── Runs ─────────────────────────────────────────────────────────────────────────────────────────────────────


def _without(input_: Fields, *names: str) -> Fields:
  return {key: value for key, value in input_.items() if key not in names}


async def _update_narrative(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  changes = _without(input_, "fiscal_period_id")
  saved = await workflow_service.update_arsredovisning_narrative(books_context(ctx), input_["fiscal_period_id"], changes, dry_run=dry_run)
  return books_outcome(saved, _narrative_out)


async def _update_compliance(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  answers = _without(input_, "fiscal_period_id")
  saved = await workflow_service.update_arsredovisning_compliance(books_context(ctx), input_["fiscal_period_id"], answers, dry_run=dry_run)
  return books_outcome(saved, _compliance_out)


async def _create_version(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  created = await workflow_service.create_arsredovisning_version(
    books_context(ctx),
    input_["fiscal_period_id"],
    _without(input_, "fiscal_period_id", "expected_content_hash"),
    dry_run=dry_run,
    expected_content_hash=input_.get("expected_content_hash"),
  )
  return books_outcome(created, _version_out)


async def _list_signatories(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  roster = await workflow_service.list_arsredovisning_signatories(books_context(ctx), input_["fiscal_period_id"])
  return books_outcome(roster, lambda rows: {"signatures": [_signature_out(row) for row in rows]})


async def _add_signatory(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  signer = _without(input_, "fiscal_period_id")
  added = await workflow_service.add_arsredovisning_signatory(books_context(ctx), input_["fiscal_period_id"], signer, dry_run=dry_run)
  return books_outcome(added, _signature_out)


async def _record_signature(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  transition: Fields = {"status": input_["status"]}
  if input_["status"] == "signed":
    transition |= {
      "annual_report_version_id": input_["annual_report_version_id"],
      "signing_method": input_["signing_method"],
      "evidence_reference": js_trim(input_["evidence_reference"]),
    }
    if input_.get("signed_at"):
      transition["signed_at"] = input_["signed_at"]
  recorded = await workflow_service.record_arsredovisning_signature(
    books_context(ctx), input_["fiscal_period_id"], input_["signature_id"], transition, dry_run=dry_run
  )
  return books_outcome(recorded, _signature_out)


async def _request_signatures(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  requested = await bankid_signing.request_arsredovisning_signatures(
    books_context(ctx),
    {
      "fiscal_period_id": input_["fiscal_period_id"],
      "version_id": input_["version_id"],
      "signers": [
        {"signature_id": signer["signature_id"], "email": signer.get("email"), "user_id": signer.get("user_id"), "personal_number": None}
        for signer in input_["signers"]
      ],
      "message": input_.get("message"),
      "expires_in_days": input_.get("expires_in_days"),
      "send_email": input_.get("send_email"),
      "created_via": "mcp" if ctx.pending_operation_id else "api",
    },
    dry_run=dry_run,
  )
  return books_outcome(requested)


async def _remove_signatory(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(
    await workflow_service.remove_arsredovisning_signatory(books_context(ctx), input_["fiscal_period_id"], input_["signature_id"], dry_run=dry_run)
  )


async def _validate_ixbrl(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(
    await file_service.validate_arsredovisning_ixbrl(
      books_context(ctx),
      {"fiscal_period_id": input_["fiscal_period_id"], "version_id": input_.get("version_id"), "proposed_dividend": input_.get("proposed_dividend")},
    )
  )


# ── What a staged call says ──────────────────────────────────────────────────────────────────────────────────


def _fixed_title(title: str) -> StageTitle:
  return lambda _input, _preview=None: title


def _create_version_title(input_: Fields, _preview: Fields | None = None) -> str:
  return "Lås årsredovisningen för underskrift" if input_["action"] == "finalize" else "Spara en version av årsredovisningen"


def _pin_content_hash(input_: Fields, preview: Fields) -> Fields:
  """The approver approves the content the preview hashed: a commit after the books or texts changed is refused instead of freezing
  unseen content."""
  return {"expected_content_hash": preview["content_hash"], **input_}


def _add_signatory_title(input_: Fields, _preview: Fields | None = None) -> str:
  return f"Lägg till undertecknare: {input_['signer_name']} ({input_['role']})"


_META = {"request_id": "req_…", "api_version": "2026-05-12"}
_SIGNATURE_EXAMPLE: Fields = {
  "signature_id": "5b1c…",
  "fiscal_period_id": "7c2b…",
  "annual_report_version_id": None,
  "role": "Styrelseledamot",
  "signer_name": "Anna Andersson",
  "status": "pending",
  "signed_at": None,
  "signing_method": None,
  "evidence_reference": None,
  "evidence_recorded_at": None,
  "created_at": "2027-03-02T09:00:00Z",
}

ARSREDOVISNING_UPDATE_NARRATIVE = Operation(
  id="arsredovisning.update-narrative",
  kind="write",
  scope="bookkeeping:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Edit the årsredovisning texts: förvaltningsberättelse, resultatdisposition, disclosure notes and K3 note texts.",
    description="Saves the narrative overrides for a räkenskapsår's årsredovisning, as the dashboard's text step does. Only the fields sent change; null clears a field back to the generated text. Covers the förvaltningsberättelse (description, important_events), the resultatdisposition text and proposed_dividend, the årsstämma date and decision, the ÅRL 5 kap. disclosures (long-term debt, ställda säkerheter, eventualförpliktelser), koncernförhållanden, a manual medelantal anställda, K3 note texts (note_overrides replaces the whole object), the K3 kassaflödesanalys omission, the K3 disclosure answers (disclosure_answers by requirement id: {applies, text, choice, confirmed}; read the open ones from the validation issues and the k3_disclosures of the report), the kind of each equity verifikat the ledger cannot classify (equity_movement_overrides by journal_entry_id) and whether the K3 equity specification is its own statement (equity_statement_separate). disclosure_answers and equity_movement_overrides merge: only the keys sent change and null removes one. For a K2 årsredovisning, fixed_asset_note_rows states the few rows of the anläggningstillgångar note that neither the anläggningsregister nor the ledger can tell apart, per balance sheet post and in whole kronor: omräkningsdifferenser (cost.omrakningsdifferenser, depreciation.omrakningsdifferenser) and where a nedskrivning booked on the post's write-down accounts outside the register came from or went (impairment.fusion, impairment.forsaljningar, impairment.omklassificeringar, impairment.omrakningsdifferenser). The rest of the note is derived: each asset in the register says how it was acquired (acquisition_type on the asset), which puts it on the Inköp, Rörelseförvärv, Fusion or Omklassificeringar row. The rows merge one by one: a row sent replaces that row, null removes a row, a post or all of them. A save clears the narrative confirmation in the compliance profile. Allowed after the period is closed; refused once a Bolagsverket submission is registrerad. Idempotent. Dry-runnable.",
    use_when="Writing or correcting the texts of the årsredovisning before a version is frozen for signing.",
    do_not_use_for="The compliance profile answers (PATCH .../arsredovisning/compliance), the figures (they come from the books), or freezing the document (POST .../arsredovisning/versions).",
    pitfalls=(
      "A version already frozen keeps its text: freeze a new version after editing.",
      "agm_disposition_outcome alternative_decision needs agm_disposition_decision text (400 VALIDATION_ERROR).",
      "parent_company_org_number is an organisationsnummer or a foreign registration id; a personnummer is refused.",
      "Registered at Bolagsverket: 409 ARSREDOVISNING_REGISTERED.",
      "Saving clears narrative_confirmed: confirm again with PATCH .../compliance {\"narrative_confirmed\": true}.",
      "A disclosure_answers key must be a requirement id of the K3 disclosure matrix (for example not.handelser_efter_balansdagen); an unknown id is 400 VALIDATION_ERROR.",
      "A K2 year reads one disclosure answer: not.lan_ledande (lån till ledande befattningshavare, ÅRL 5 kap. 18 §), whose text prints as its own note when applies is true; applies true without text is an error that keeps the document from being frozen. A K2 year does not use the other disclosure_answers.",
      "fixed_asset_note_rows: amounts are positive as the taxonomy names the row, so an omräkningsdifferens that lowers anskaffningsvärden is negative and one that lowers accumulated avskrivningar or nedskrivningar is positive. Every stated row must be booked: an impairment.* row is taken out of what the post's write-down accounts moved beyond the register, an omräkningsdifferens is what its anskaffnings- or avskrivningskonton moved beyond it. Each post with stated rows must tie to its books at the end of the year and at its start, or the document cannot be frozen. Anskaffningsvärden and avskrivningar that came by rörelseförvärv, fusion or omklassificering are not stated: set acquisition_type on the asset. Refused with 400 for a K3 year, whose note is the register's.",
      "fixed_asset_note_rows omräkningsdifferenser carry forward: the amount stays in the post's opening balances every later year, because it is still on the post's accounts and the register does not hold it. When the asset is sold or scrapped, state the opposite amount that year to take it out.",
    ),
    example={
      "request": {"agm_date": "2027-05-20", "description": "Bolaget bedriver konsultverksamhet inom IT."},
      "response": {
        "data": {
          "agm_date": "2027-05-20",
          "description": "Bolaget bedriver konsultverksamhet inom IT.",
          "fiscal_period_id": "7c2b…",
          "narrative_id": "1f0e…",
          "updated_at": "2027-03-02T09:00:00Z",
        },
        "meta": _META,
      },
    },
  ),
  input=UpdateNarrativeInput,
  output=NarrativeOutput,
  error_codes=(
    "PERIOD_NOT_FOUND",
    "ARSREDOVISNING_REGISTERED",
    "CONFLICT",
  ),
  http=OperationHttpBinding(method="POST", path=f"{_BASE}/narrative", path_params={"id": "fiscal_period_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_update_arsredovisning_narrative",
    title="Update Annual Report Narrative",
    description="Stage an edit of the årsredovisning texts: förvaltningsberättelse, resultatdisposition, AGM date and decision, ÅRL 5 kap. disclosures, K3 note texts and K3 disclosure answers. Only sent fields change; null resets to the generated text.",
    keywords=(
      "förvaltningsberättelse",
      "årsredovisning text",
      "resultatdisposition",
      "noter",
      "årsstämma",
      "ställda säkerheter",
      "eventualförpliktelser",
    ),
    stage=OperationStage(pending_type="update_arsredovisning_narrative", title=_fixed_title("Ändra årsredovisningens texter")),
  ),
  run=_update_narrative,
)

ARSREDOVISNING_UPDATE_COMPLIANCE = Operation(
  id="arsredovisning.update-compliance",
  kind="write",
  scope="bookkeeping:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Answer the årsredovisning compliance questions and record the confirmations.",
    description="Sparse update of the compliance profile the ÅRL, K2 and K3 checks read: publikt bolag, likvidation, listed securities, moderföretag and group size, foreign branch, crypto, share-based payments, convertibles, building revenue share, deferred tax, the K3 scope questions (previous_year_framework: the framework of the previous årsredovisning, none for the first one; has_other_temporary_differences), reporting currency, revisionsberättelse, dividend prudence. narrative_confirmed, k2_assessment_confirmed and signer_roster_confirmed record (true) or withdraw (false) the user's confirmations with a timestamp. Answers the recomputed eligibility, validation and capabilities. Idempotent. Dry-runnable.",
    use_when="The validation (gnubok_validate_arsredovisning) reports an unanswered compliance question or a missing confirmation.",
    do_not_use_for="The document texts (POST .../arsredovisning/narrative) or the signer roster itself (POST .../arsredovisning/signatures).",
    pitfalls=(
      "An unanswered question is null, never false: false is a legal assertion that the condition does not apply.",
      "signer_roster_confirmed asserts the roster matches the board and VD registered at Bolagsverket; any later roster change clears it.",
      "is_parent_company false also clears parent_group_size and prepares_consolidated_accounts.",
      "Send at least one field (400 VALIDATION_ERROR otherwise).",
    ),
    example={
      "request": {"is_public_limited_company": False, "k2_assessment_confirmed": True},
      "response": {
        "data": {
          "profile": {"annual_report_profile_id": "9d3a…", "is_public_limited_company": False},
          "report_summary": {"distributable_equity": 412000, "proposed_dividend": 0},
          "validation": {"error_count": 0, "issues": [], "ok": True, "stage": "draft", "warning_count": 1},
        },
        "meta": _META,
      },
    },
  ),
  input=UpdateComplianceInput,
  output=ComplianceOutput,
  error_codes=("PERIOD_NOT_FOUND",),
  http=OperationHttpBinding(method="PATCH", path=f"{_BASE}/compliance", path_params={"id": "fiscal_period_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_update_arsredovisning_compliance",
    title="Update Annual Report Compliance Answers",
    description="Stage answers to the årsredovisning compliance questions (publikt bolag, moderföretag, revisionsberättelse, ...) or the narrative, K2-assessment and signer-roster confirmations. Unanswered stays null; false asserts the condition does not apply.",
    keywords=(
      "årsredovisning",
      "k2",
      "k3",
      "bekräfta",
      "undertecknare",
      "revisionsberättelse",
      "moderföretag",
    ),
    stage=OperationStage(pending_type="update_arsredovisning_compliance", title=_fixed_title("Ändra årsredovisningens kontrollfrågor")),
  ),
  run=_update_compliance,
)

ARSREDOVISNING_CREATE_VERSION = Operation(
  id="arsredovisning.create-version",
  kind="write",
  scope="bookkeeping:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Freeze an immutable årsredovisning version: a draft snapshot, or the version that gets signed.",
    description="Builds the årsredovisning from a complete read of the books (refused while an SIE import is unfinished) and stores it as an immutable version with its content hash. action snapshot stores a draft; action finalize requires every signing-stage check to pass, marks the version ready_for_signature, supersedes an earlier ready or signed version and binds the signer roster to it. certificate_signer names who signs the fastställelseintyg. expected_content_hash (from a dry run) makes the call refuse when the content has changed since. Answers 201 with the version. Idempotent. Dry-runnable: the dry run answers the content hash and the validation counts.",
    use_when="The texts, compliance answers and signer roster are done and the document is to be signed (finalize), or a checkpoint of the draft is wanted (snapshot).",
    do_not_use_for="Filing with Bolagsverket (dashboard only, BankID), recording signatures (PATCH .../signatures/{signatureId}) or reading the document (GET .../arsredovisning/pdf).",
    pitfalls=(
      "Statements that do not tie, or (finalize) any signing-stage error, answer 409 ARSREDOVISNING_INCOMPLETE with the validation in details: run gnubok_validate_arsredovisning with stage signing first.",
      "finalize needs a confirmed signer roster (PATCH .../compliance {\"signer_roster_confirmed\": true}) and at least one signer.",
      "Content changed since the hash you pass: 409 ARSREDOVISNING_CONTENT_CHANGED; dry-run again and review.",
      "A new finalize supersedes the previous ready_for_signature version; signatures recorded on it do not carry over.",
      "Refused while an SIE import is unfinished: complete or undo it first.",
    ),
    example={
      "request": {"action": "finalize", "certificate_signer": {"first_name": "Anna", "last_name": "Andersson", "role": "Styrelseledamot"}},
      "response": {
        "data": {
          "annual_report_version_id": "4e7d…",
          "content_hash": "9f86d081…",
          "created_at": "2027-03-02T09:00:00Z",
          "entry_point": "k2-ab-risbs-2024-09-12",
          "finalized_at": "2027-03-02T09:00:00Z",
          "framework": "k2",
          "status": "ready_for_signature",
          "taxonomy_version": "2024-09-12",
          "version_number": 2,
        },
        "meta": _META,
      },
    },
  ),
  input=CreateVersionInput,
  output=VersionOutput,
  error_codes=(
    "PERIOD_NOT_FOUND",
    "ARSREDOVISNING_INCOMPLETE",
    "ARSREDOVISNING_CONTENT_CHANGED",
    "CONFLICT",
  ),
  http=OperationHttpBinding(method="POST", path=f"{_BASE}/versions", path_params={"id": "fiscal_period_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_create_arsredovisning_version",
    title="Create Annual Report Version",
    description="Stage freezing an immutable årsredovisning version: snapshot (draft) or finalize (ready for signing; needs every signing check green and a confirmed signer roster). Approval freezes exactly the content hash the preview shows.",
    keywords=(
      "årsredovisning",
      "lås version",
      "färdigställ",
      "för underskrift",
      "fastställelseintyg",
      "version",
    ),
    stage=OperationStage(pending_type="create_arsredovisning_version", title=_create_version_title, pin_params=_pin_content_hash),
  ),
  run=_create_version,
)

ARSREDOVISNING_LIST_SIGNATORIES = Operation(
  id="arsredovisning.list-signatories",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="The årsredovisning signer roster and its signatures.",
    description="The current signer slots for the räkenskapsår: the unbound pending roster while one exists, otherwise the slots bound to the latest version with their status, signing date, method and evidence reference. The signature_id values are what PATCH and DELETE .../signatures/{signatureId} take; finalizing a version may create new slots bound to it. Read-only.",
    use_when="Before adding a signer (avoid duplicates) or to find the slot to record a signature on after a version is finalized.",
    do_not_use_for="The report content (gnubok_preview_arsredovisning) or the version list (gnubok_list_arsredovisning_versions).",
    pitfalls=("Declined slots are listed too; they do not appear in the document.",),
    example={"response": {"data": {"signatures": [_SIGNATURE_EXAMPLE]}, "meta": _META}},
  ),
  input=FiscalPeriodInput,
  output=SignatoriesOutput,
  error_codes=("PERIOD_NOT_FOUND",),
  http=OperationHttpBinding(method="GET", path=f"{_BASE}/signatures", path_params={"id": "fiscal_period_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_list_arsredovisning_signatories",
    title="List Årsredovisning Signatories",
    description="The årsredovisning signer roster for a fiscal period: each slot with role, name, status, signing date and method. Call before gnubok_add_arsredovisning_signature (avoid duplicates) and to see who has not signed. Declined slots are listed too.",
    keywords=(
      "underskrifter årsredovisning",
      "vem ska skriva under",
      "undertecknare",
      "styrelsens underskrifter",
      "signaturer årsredovisning",
    ),
  ),
  run=_list_signatories,
)

ARSREDOVISNING_ADD_SIGNATORY = Operation(
  id="arsredovisning.add-signatory",
  kind="write",
  scope="bookkeeping:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Add a board member or the VD to the årsredovisning signer roster.",
    description="Adds a pending signer slot (role and name) to the roster for the räkenskapsår. ÅRL 2 kap. 7 § requires every ordinarie styrelseledamot and the VD, if any, to sign. This records who is to sign; it signs nothing and involves no BankID. Any roster change clears the signer roster confirmation. Answers 201 with the slot. Idempotent. Dry-runnable.",
    use_when="Setting up who signs, before finalizing a version (POST .../arsredovisning/versions action finalize).",
    do_not_use_for="Recording that someone signed (PATCH .../signatures/{signatureId}) or filing with Bolagsverket.",
    pitfalls=(
      "The same role and name twice on the unbound roster answers 409 ARSREDOVISNING_SIGNER_ALREADY_EXISTS.",
      "signer_name is the name as registered at Bolagsverket; a personnummer is refused (400).",
      "Confirm the roster afterwards: PATCH .../compliance {\"signer_roster_confirmed\": true}.",
    ),
    example={"request": {"role": "Styrelseledamot", "signer_name": "Anna Andersson"}, "response": {"data": _SIGNATURE_EXAMPLE, "meta": _META}},
  ),
  input=AddSignatoryInput,
  output=SignatureOutput,
  error_codes=(
    "PERIOD_NOT_FOUND",
    "ARSREDOVISNING_SIGNER_ALREADY_EXISTS",
  ),
  http=OperationHttpBinding(method="POST", path=f"{_BASE}/signatures", path_params={"id": "fiscal_period_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_add_arsredovisning_signature",
    title="Add Annual Report Signer",
    description="Stage adding a styrelseledamot, styrelseordförande or VD to the årsredovisning signer roster (who is to sign). Signs nothing, no BankID. Names only, never a personnummer. Clears the roster confirmation.",
    keywords=(
      "underskrift",
      "undertecknare",
      "styrelseledamot",
      "vd",
      "årsredovisning",
      "skriva under",
    ),
    stage=OperationStage(pending_type="add_arsredovisning_signature", title=_add_signatory_title),
  ),
  run=_add_signatory,
)

ARSREDOVISNING_RECORD_SIGNATURE = Operation(
  id="arsredovisning.record-signature",
  kind="write",
  scope="bookkeeping:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Record that a signer signed the frozen årsredovisning version, or declined.",
    description="status signed records the evidence of a signature made outside the product (a paper original or an advanced e-signature): the ready_for_signature version it is for, the method, where the original is kept (evidence_reference) and the signing time. status declined marks the slot declined. Only a pending slot of this period transitions, once. ÅRL requires each signer to date their signature; the date must fall between the version's finalization and today. Idempotent. Dry-runnable.",
    use_when="The board has signed the printed or e-signed document and the signatures are to be registered.",
    do_not_use_for="Adding signers (POST .../signatures), filing with Bolagsverket, or BankID signing in Fortknox (POST .../versions/{versionId}/signing-request).",
    pitfalls=(
      "A version that is not ready_for_signature answers 409 ARSREDOVISNING_VERSION_NOT_SIGNABLE.",
      "A slot already signed or declined, bound to another version, or of another period answers 409 SIGNATURE_INVALID_TRANSITION.",
      "A signed_at before finalization or in the future answers 400 ARSREDOVISNING_SIGNATURE_DATE_INVALID.",
      "evidence_reference is archive:<ref>, document:<id> or receipt:<ref>, not free text.",
      "Recorded signatures cannot be undone: finalize a new version instead.",
      "signing_method bankid answers 422 SIGNING_METHOD_RESERVED: it is set only when the board signs with BankID in Fortknox. A BankID signature made in another service is advanced_e_signature.",
      "A slot covered by an open or partly signed BankID signing request answers 409 ARSREDOVISNING_SIGNING_TRACK_MIXED: a version is signed one way.",
      "A revisor's slot (the revisorspåteckning) is recorded only after every board slot of the version is signed (409 ARSREDOVISNING_PATECKNING_BEFORE_BOARD), in the board's medium: advanced_e_signature when the board signed electronically, paper_original when it signed on paper (409 ARSREDOVISNING_PATECKNING_MEDIUM_MIXED), and once the profile's auditor_opinion is answered (409 ARSREDOVISNING_PATECKNING_OPINION_MISSING). The opinion and auditor_firm_name are frozen on the slot as it is signed.",
    ),
    example={
      "request": {
        "annual_report_version_id": "4e7d…",
        "evidence_reference": "archive:AR-2026-1",
        "signed_at": "2027-03-05T10:00:00Z",
        "signing_method": "paper_original",
        "status": "signed",
      },
      "response": {
        "data": {
          **_SIGNATURE_EXAMPLE,
          "annual_report_version_id": "4e7d…",
          "evidence_reference": "archive:AR-2026-1",
          "signed_at": "2027-03-05T10:00:00Z",
          "signing_method": "paper_original",
          "status": "signed",
        },
        "meta": _META,
      },
    },
  ),
  input=RecordSignatureInput,
  output=SignatureOutput,
  error_codes=(
    "ARSREDOVISNING_VERSION_NOT_SIGNABLE",
    "SIGNATURE_INVALID_TRANSITION",
    "ARSREDOVISNING_SIGNATURE_DATE_INVALID",
    "SIGNING_METHOD_RESERVED",
    "ARSREDOVISNING_SIGNING_TRACK_MIXED",
    "ARSREDOVISNING_PATECKNING_BEFORE_BOARD",
    "ARSREDOVISNING_PATECKNING_MEDIUM_MIXED",
    "ARSREDOVISNING_PATECKNING_OPINION_MISSING",
  ),
  http=OperationHttpBinding(method="PATCH", path=f"{_BASE}/signatures/:signatureId", path_params={"id": "fiscal_period_id", "signatureId": "signature_id"}),
  volatile_preview_keys=("signed_at",),
  run=_record_signature,
)

ARSREDOVISNING_REQUEST_SIGNATURES = Operation(
  id="arsredovisning.request-signatures",
  kind="write",
  scope="bookkeeping:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Send a locked årsredovisning version to the board for BankID signing: one link per signer slot.",
    description="For a ready_for_signature version. Renders the copy the board signs (no dates or lines to fill in: each date is in the BankID signature), archives it and creates a signing request with one signer per pending slot, mailed when an email is given. Each BankID signature fills its slot (signing_method bankid, the signing time); when the last one lands the version is signed and can be filed. The signer's BankID name must match the slot's name, or the signature is refused (Bolagsverket checks the names). Read progress with GET /signing-requests/{id}. The fastställelseintyg is signed at Bolagsverket after the årsstämma, not here. Dry-runnable.",
    use_when="The årsredovisning is locked and every board member and the VD can sign with Swedish BankID.",
    do_not_use_for="A board where someone lacks Swedish BankID (sign elsewhere and record each signature with PATCH .../signatures/{signatureId}), or the fastställelseintyg.",
    pitfalls=(
      "Every pending slot gets a signer; list them with GET .../signatures. A slot you leave out is still included, without an email.",
      "ARSREDOVISNING_SIGNING_TRACK_MIXED: a slot already has a signature recorded by hand; this version is signed that way.",
      "SIGNING_REQUEST_ALREADY_OPEN: the version already waits in another request (details.signing_request_id).",
      "A name in the roster that differs from the signer's BankID name is refused at signing (SIGNING_NAME_MISMATCH): fix the name and lock a new version.",
      "Locking a new version cancels this request; signatures already made stay on the old version.",
      "SIGNING_CAPABILITY_BLOCKED: the company does not have signing.",
    ),
    example={
      "request": {"signers": [{"email": "anna@example.se", "signature_id": "7c1a…"}]},
      "response": {
        "data": {
          "document_id": "4f1c…",
          "document_sha256": "9b2e…",
          "expires_at": "2027-03-19T09:00:00.000Z",
          "signers": [
            {
              "annual_report_signature_id": "7c1a…",
              "email": "anna@example.se",
              "email_sent": True,
              "lock": "none",
              "name": "Anna Svensson",
              "position": 1,
              "signer_id": "2c7b…",
              "url": None,
            }
          ],
          "signing_request_id": "8e1d…",
          "status": "open",
          "title": "Årsredovisning för räkenskapsåret 2026-01-01 till 2026-12-31",
        },
        "meta": _META,
      },
    },
  ),
  input=RequestSignaturesInput,
  output=SigningRequestCreatedOutput,
  error_codes=(
    "SIGNING_UNAVAILABLE",
    "SIGNING_CAPABILITY_BLOCKED",
    "ARSREDOVISNING_VERSION_NOT_SIGNABLE",
    "ARSREDOVISNING_SIGNING_TRACK_MIXED",
    "SIGNING_REQUEST_ALREADY_OPEN",
    "SIGNING_SIGNERS_INVALID",
    "PERIOD_NOT_FOUND",
    "NOT_FOUND",
  ),
  http=OperationHttpBinding(
    method="POST", path=f"{_BASE}/versions/:versionId/signing-request", path_params={"id": "fiscal_period_id", "versionId": "version_id"}
  ),
  mcp=OperationMcpBinding(
    name="gnubok_request_arsredovisning_signatures",
    title="Request Annual Report Signatures",
    description="Stage sending a locked årsredovisning version to the board for BankID signing, one link per signer slot, mailed at approval. Each board member signs in person; the last signature makes the version signed.",
    keywords=(
      "signera årsredovisning",
      "styrelsen signerar",
      "underskrift årsredovisning",
      "bankid årsredovisning",
      "skicka årsredovisning för underskrift",
    ),
    stage=OperationStage(
      pending_type="request_arsredovisning_signatures", title=_fixed_title("Skicka årsredovisningen till styrelsen för underskrift med BankID")
    ),
  ),
  run=_request_signatures,
)

ARSREDOVISNING_REMOVE_SIGNATORY = Operation(
  id="arsredovisning.remove-signatory",
  kind="write",
  scope="bookkeeping:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Remove a signer from the årsredovisning roster before a version binds it.",
    description="Deletes a pending signer slot that no version has bound yet. Slots bound to a finalized version stay (they are part of what gets signed): finalize a new version with the corrected roster instead. Any roster change clears the signer roster confirmation. Idempotent. Dry-runnable.",
    use_when="A signer was added by mistake or has left the board before the version is finalized.",
    do_not_use_for="Declining a bound slot (PATCH .../signatures/{signatureId} {\"status\": \"declined\"}).",
    pitfalls=(
      "A bound, signed or declined slot answers 409 ARSREDOVISNING_SIGNER_ROSTER_LOCKED.",
      "Takes no body.",
    ),
    example={"response": {"data": {"deleted": True, "signature_id": "5b1c…"}, "meta": _META}},
  ),
  input=SignatureSlotInput,
  output=RemovedSignatoryOutput,
  error_codes=("ARSREDOVISNING_SIGNER_ROSTER_LOCKED",),
  http=OperationHttpBinding(method="DELETE", path=f"{_BASE}/signatures/:signatureId", path_params={"id": "fiscal_period_id", "signatureId": "signature_id"}),
  run=_remove_signatory,
)

ARSREDOVISNING_VALIDATE_IXBRL = Operation(
  id="arsredovisning.validate-ixbrl",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Pre-flight the generated iXBRL årsredovisning against Bolagsverket's kontrollera rules.",
    description="Generates the K2 inline XBRL document (the live draft, or a frozen version with version_id) and runs the local mirror of Bolagsverket's kontrollera checks on it, plus a generation dry run and the 5 MB size limit. Issues carry the Bolagsverket code where one exists (e.g. 1107 missing signers) or ACC-*. Nothing is sent to Bolagsverket. Read-only.",
    use_when="Before a digital filing, or to see why the iXBRL document is not ready.",
    do_not_use_for="The ÅRL/K2 completeness checks per stage (gnubok_validate_arsredovisning), or the document itself (GET .../arsredovisning/ixbrl, v1 only).",
    pitfalls=(
      # K3 documents exist only behind FORTKNOX_K3_IXBRL_ENABLED (default off).
      "K2 and K3 aktiebolag: a K3 year is checked with the K3 rules (ACC-K3-*), and a K3 document built from fallbacks (equity from closing balances, the summary cash flow) does not pass."
      if k3_ixbrl_enabled()
      else "K2 aktiebolag only: the iXBRL generator does not produce K3 documents.",
      "A validation with issues still answers 200; read ok and error_count.",
      "An unknown version_id answers 404 NOT_FOUND.",
    ),
    example={
      "request": {"fiscal_period_id": "7c2b…"},
      "response": {
        "data": {
          "annual_report_version_id": None,
          "entry_point": "k2-ab-risbs-2024-09-12",
          "error_count": 1,
          "generated_bytes": 84211,
          "issues": [{"code": "1107", "message": "Underskrifter saknas.", "severity": "error"}],
          "ok": False,
          "period": {"end": "2026-12-31", "start": "2026-01-01"},
          "warning_count": 0,
        },
        "meta": _META,
      },
    },
  ),
  input=ValidateIxbrlInput,
  output=IxbrlValidationOutput,
  error_codes=(
    "PERIOD_NOT_FOUND",
    "NOT_FOUND",
  ),
  http=OperationHttpBinding(method="GET", path=f"{_BASE}/ixbrl/validate", path_params={"id": "fiscal_period_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_validate_arsredovisning_ixbrl",
    title="Validate Annual Report iXBRL",
    description="Pre-flight the generated iXBRL årsredovisning (live draft or a frozen version) against Bolagsverket's kontrollera rules, plus generation and the 5 MB limit. Different from gnubok_validate_arsredovisning (the ÅRL/K2 completeness checks). Sends nothing.",
    keywords=(
      "ixbrl",
      "kontrollera",
      "bolagsverket",
      "digital inlämning",
      "årsredovisning",
      "validera",
    ),
  ),
  run=_validate_ixbrl,
)

ARSREDOVISNING_OPERATIONS: tuple[Operation, ...] = (
  ARSREDOVISNING_UPDATE_NARRATIVE,
  ARSREDOVISNING_UPDATE_COMPLIANCE,
  ARSREDOVISNING_CREATE_VERSION,
  ARSREDOVISNING_LIST_SIGNATORIES,
  ARSREDOVISNING_ADD_SIGNATORY,
  ARSREDOVISNING_RECORD_SIGNATURE,
  ARSREDOVISNING_REQUEST_SIGNATURES,
  ARSREDOVISNING_REMOVE_SIGNATORY,
  ARSREDOVISNING_VALIDATE_IXBRL,
)
