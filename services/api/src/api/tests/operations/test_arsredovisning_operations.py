"""The årsredovisning operations run their services (src/lib/operations/arsredovisning.ts). Accounted tests them through its doors,
whose test files come with the v1 routes and the MCP tools (public_api.api.03, mcp.api.04); what each operation says of itself and
accepts is pinned to Accounted in tests/parity/agent/test_parity_agent_api07_part1.py."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.annual_report import bankid_signing
from api.bookkeeping.fiscal_year_service import OperationOutcome as BooksOutcome
from api.closing import service as closing
from api.common.logger import create_logger
from api.common.zod import parse, zod_output
from api.operations import arsredovisning
from api.operations.types import Operation, OperationContext, OperationOutcome
from api.tests.annual_report.versions import ReportVersions
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Report(ReportVersions):
  """The operations as a door runs them, over one räkenskapsår whose report is built from `model`."""

  def __init__(self, reported: ReportVersions, monkeypatch: pytest.MonkeyPatch) -> None:
    super().__init__(reported.session, reported.seeded)
    self.period, self.report = str(self.seeded.fiscal_period_id), self.model()

    async def build(*_args: Any, **_options: Any) -> Any:
      return self.report

    async def lease(_session: Any, _company_id: Any, _purpose: str, read: Any) -> Any:
      return await read()

    monkeypatch.setattr(closing, "build_canonical_annual_report", build)
    monkeypatch.setattr("api.sie.service.with_sie_period_read", lease)

  async def run(self, operation: Operation, *, dry_run: bool = False, approval_of: UUID | None = None, **body: Any) -> OperationOutcome:
    ctx = OperationContext(
      session=self.session, company_id=self.seeded.company_id, user_id=self.seeded.user_id, log=create_logger("test"), pending_operation_id=approval_of
    )
    return await operation.run(ctx, zod_output(parse(operation.input, {"fiscal_period_id": self.period, **body})), dry_run=dry_run)

  async def answer(self, operation: Operation, **body: Any) -> Any:
    """What a run answers, held to the operation's output."""
    outcome = await self.run(operation, **body)
    assert outcome.ok, outcome
    parse(operation.output, outcome.data)
    return outcome.data

  async def rows(self, table: str) -> int:
    return await self.session.scalar(text(f"SELECT count(*) FROM {table} WHERE company_id = :c"), {"c": self.seeded.company_id}) or 0


@pytest_asyncio.fixture
async def report(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Report:
  return Report(ReportVersions(session, await seed_company(session)), monkeypatch)


async def test_narrative_answers_its_id_by_name_and_no_company(report: Report) -> None:
  preview = await report.run(arsredovisning.ARSREDOVISNING_UPDATE_NARRATIVE, dry_run=True, description="Ny text.")
  assert (preview.ok, preview.dry_run, preview.preview["fields"]) == (True, True, ["description"])
  assert await report.rows("arsredovisning_narratives") == 0

  saved = await report.answer(arsredovisning.ARSREDOVISNING_UPDATE_NARRATIVE, description="Ny text.", proposed_dividend=100.5)
  assert (saved["fiscal_period_id"], saved["description"], saved["proposed_dividend"]) == (report.period, "Ny text.", 100.5)
  assert saved["narrative_id"] == str(await report.session.scalar(text("SELECT id FROM arsredovisning_narratives")))
  assert not {"id", "company_id"} & set(saved)
  missing = await report.run(arsredovisning.ARSREDOVISNING_UPDATE_NARRATIVE, fiscal_period_id=str(uuid4()), description="Ny text.")
  assert (missing.ok, missing.code) == (False, "PERIOD_NOT_FOUND")


async def test_compliance_answers_the_recomputed_checks_with_the_profiles_id_by_name(report: Report) -> None:
  report.report["profile"]["id"] = str(uuid4())
  assert (await report.run(arsredovisning.ARSREDOVISNING_UPDATE_COMPLIANCE, dry_run=True, is_public_limited_company=False)).preview["changes"] == {
    "is_public_limited_company": False
  }
  assert await report.rows("annual_report_profiles") == 0
  answered = await report.answer(arsredovisning.ARSREDOVISNING_UPDATE_COMPLIANCE, is_public_limited_company=False)
  assert answered["profile"]["annual_report_profile_id"] == report.report["profile"]["id"]
  assert not {"id", "company_id"} & set(answered["profile"])
  assert answered["validation"]["ok"] is True
  assert answered["report_summary"] == {"proposed_dividend": None, "distributable_equity": 20}
  assert await report.rows("annual_report_profiles") == 1


async def test_version_freezes_the_content_the_dry_run_hashed(report: Report) -> None:
  preview = await report.run(arsredovisning.ARSREDOVISNING_CREATE_VERSION, dry_run=True, action="snapshot")
  content_hash = preview.preview["content_hash"]
  assert await report.rows("annual_report_versions") == 0
  changed = await report.run(arsredovisning.ARSREDOVISNING_CREATE_VERSION, action="snapshot", expected_content_hash="0" * 64)
  assert (changed.code, changed.details) == ("ARSREDOVISNING_CONTENT_CHANGED", {"expected_content_hash": "0" * 64, "content_hash": content_hash})

  outcome = await report.run(arsredovisning.ARSREDOVISNING_CREATE_VERSION, action="snapshot", expected_content_hash=content_hash)
  assert (outcome.ok, outcome.created) == (True, True)
  parse(arsredovisning.VersionOutput, outcome.data)
  assert set(outcome.data) == set(arsredovisning.VersionOutput.model_fields)
  assert (outcome.data["version_number"], outcome.data["status"], outcome.data["content_hash"]) == (1, "draft", content_hash)


async def test_the_roster_lists_adds_and_removes_slots_without_user_ids(report: Report) -> None:
  assert await report.answer(arsredovisning.ARSREDOVISNING_LIST_SIGNATORIES) == {"signatures": []}
  anna = {"role": "Styrelseledamot", "signer_name": "Anna Andersson"}
  assert (await report.run(arsredovisning.ARSREDOVISNING_ADD_SIGNATORY, dry_run=True, **anna)).preview["signer_name"] == "Anna Andersson"
  assert await report.rows("arsredovisning_signature_requests") == 0

  slot = await report.answer(arsredovisning.ARSREDOVISNING_ADD_SIGNATORY, **anna)
  assert set(slot) == set(arsredovisning.SignatureOutput.model_fields)
  assert (slot["role"], slot["signer_name"], slot["status"], slot["annual_report_version_id"]) == ("Styrelseledamot", "Anna Andersson", "pending", None)
  assert (await report.run(arsredovisning.ARSREDOVISNING_ADD_SIGNATORY, **anna)).code == "ARSREDOVISNING_SIGNER_ALREADY_EXISTS"
  assert await report.answer(arsredovisning.ARSREDOVISNING_LIST_SIGNATORIES) == {"signatures": [slot]}

  ref = {"signature_id": slot["signature_id"]}
  assert (await report.run(arsredovisning.ARSREDOVISNING_REMOVE_SIGNATORY, dry_run=True, **ref)).dry_run
  assert await report.rows("arsredovisning_signature_requests") == 1
  assert await report.answer(arsredovisning.ARSREDOVISNING_REMOVE_SIGNATORY, **ref) == {**ref, "deleted": True}
  assert (await report.run(arsredovisning.ARSREDOVISNING_REMOVE_SIGNATORY, **ref)).code == "ARSREDOVISNING_SIGNER_ROSTER_LOCKED"


async def test_a_signature_is_recorded_with_its_evidence_trimmed_or_declined(report: Report) -> None:
  version = await report.add()
  signed, declined = str(await report.slot(version)), str(await report.slot(version, "VD", "Bo Berg"))
  evidence = {
    "status": "signed",
    "annual_report_version_id": str(version),
    "signing_method": "paper_original",
    "evidence_reference": " archive:AR-2026-1 ",
    "signed_at": "2026-03-05T10:00:00Z",
  }
  operation = arsredovisning.ARSREDOVISNING_RECORD_SIGNATURE
  preview = await report.run(operation, dry_run=True, signature_id=signed, **evidence)
  assert (preview.preview["evidence_reference"], preview.preview["signed_at"]) == ("archive:AR-2026-1", "2026-03-05T10:00:00Z")

  slot = await report.answer(operation, signature_id=signed, **evidence)
  assert set(slot) == set(arsredovisning.SignatureOutput.model_fields)
  assert (slot["status"], slot["signing_method"], slot["evidence_reference"]) == ("signed", "paper_original", "archive:AR-2026-1")
  assert slot["signed_at"].startswith("2026-03-05T10:00:00")
  assert (await report.answer(operation, signature_id=declined, status="declined"))["status"] == "declined"
  assert (await report.run(operation, signature_id=declined, status="declined")).code == "SIGNATURE_INVALID_TRANSITION"
  del evidence["signed_at"]
  other = str(await report.slot(version, "Styrelseordförande", "Cia Ceder"))
  assert (await report.run(operation, dry_run=True, signature_id=other, **evidence)).preview["signed_at"] > "2026-03-05"


@pytest.mark.parametrize(("approval_of", "created_via"), [(None, "api"), (uuid4(), "mcp")])
async def test_the_board_is_asked_with_what_each_slot_was_given(
  report: Report, monkeypatch: pytest.MonkeyPatch, approval_of: UUID | None, created_via: str
) -> None:
  seen: list[Any] = []

  async def service(_ctx: Any, input_: Any, *, dry_run: bool) -> BooksOutcome:
    seen.append((input_, dry_run))
    return BooksOutcome(ok=True, data={"signing_request_id": "request-1"}, created=True)

  monkeypatch.setattr(bankid_signing, "request_arsredovisning_signatures", service)
  version, anna, bo = str(uuid4()), str(uuid4()), str(uuid4())
  signers = [{"signature_id": anna, "email": " anna@example.se "}, {"signature_id": bo, "user_id": bo}]
  outcome = await report.run(arsredovisning.ARSREDOVISNING_REQUEST_SIGNATURES, approval_of=approval_of, version_id=version, signers=signers, send_email=False)
  assert (outcome.ok, outcome.created, outcome.data) == (True, True, {"signing_request_id": "request-1"})
  assert seen == [
    (
      {
        "fiscal_period_id": report.period,
        "version_id": version,
        "signers": [
          {"signature_id": anna, "email": "anna@example.se", "user_id": None, "personal_number": None},
          {"signature_id": bo, "email": None, "user_id": bo, "personal_number": None},
        ],
        "message": None,
        "expires_in_days": None,
        "send_email": False,
        "created_via": created_via,
      },
      False,
    )
  ]


async def test_the_board_cannot_be_asked_to_sign_while_signing_is_off(report: Report) -> None:
  refused = await report.run(arsredovisning.ARSREDOVISNING_REQUEST_SIGNATURES, dry_run=True, version_id=str(uuid4()), signers=[])
  assert (refused.ok, refused.code) == (False, "SIGNING_UNAVAILABLE")


async def test_the_ixbrl_pre_flight_answers_its_issues_as_data(report: Report, monkeypatch: pytest.MonkeyPatch) -> None:
  asked: list[Any] = []
  issue = {"code": "1107", "severity": "error", "message": "Underskrifter saknas."}

  async def build(_session: Any, _company_id: Any, _period_id: str, *, proposed_dividend: Any = None) -> Any:
    asked.append(proposed_dividend)
    return {"period": {"start": "2026-01-01", "end": "2026-12-31"}, "warnings": [], "entry_point_id": "k2-ab-risbs-2024-09-12"}

  async def of_version(_session: Any, _company_id: Any, _period_id: str, version_id: str) -> Any:
    asked.append(version_id)

  monkeypatch.setattr(closing, "build_ixbrl_input", build)
  monkeypatch.setattr(closing, "get_version_ixbrl_input", of_version)
  monkeypatch.setattr(closing, "generate_ixbrl_document", lambda _input: {"xhtml": "<html/>", "warnings": []})
  monkeypatch.setattr(closing, "run_preflight_checks", lambda _input: {"issues": [issue]})

  # A query string's number.
  found = await report.answer(arsredovisning.ARSREDOVISNING_VALIDATE_IXBRL, proposed_dividend="5000")
  assert (found["ok"], found["issues"], found["error_count"], found["annual_report_version_id"]) == (False, [issue], 1, None)
  version = str(uuid4())
  assert (await report.run(arsredovisning.ARSREDOVISNING_VALIDATE_IXBRL, version_id=version)).code == "NOT_FOUND"
  assert asked == [5000, version]
