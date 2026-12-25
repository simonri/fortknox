"""The årsredovisning as files (src/lib/bokslut/arsredovisning/file-service.ts), against Postgres. TestThePateckning is
src/lib/bokslut/arsredovisning/__tests__/version-pdf-pateckning.test.ts: a locked version renders as it was signed (BFL 7 kap.
1 §), so its revisorspåteckning comes from the version itself, never from the profile as it stands today. The other cases
are Fortknox's: the file names, the lease, the refusals and the iXBRL pre-flight, whose generator, rules and inputs other
closing chunks port, faked here."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.annual_report import file_service
from api.annual_report.file_service import (
  MAX_IXBRL_BYTES,
  get_arsredovisning_e_signing_pdf,
  get_arsredovisning_ixbrl_file,
  get_arsredovisning_pdf_file,
  validate_arsredovisning_ixbrl,
)
from api.annual_report.profile_service import get_annual_report_profile
from api.bookkeeping.fiscal_year_service import OperationContext
from api.closing import service as closing
from api.common.port_stub import PortStub
from api.models.closing import AnnualReportProfile, AnnualReportVersion, ArsredovisningSignatureRequest
from api.tests.annual_report.report_company import ReportCompany, make_report_company
from api.tests.annual_report.report_data import minimal_k3_data
from api.tests.invoicing.pdf_doc import pdf_page_texts
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LOCKED = datetime(2026, 2, 19, 10, tzinfo=UTC)
SIGNED = datetime(2026, 2, 20, 10, tzinfo=UTC)
AUDITED = datetime(2026, 2, 24, 10, tzinfo=UTC)
BOARD = {"role": "Styrelseledamot", "signer_name": "Karl Karlsson", "signed_at": SIGNED}


def report(framework: str = "k2", *, period_end: str = "2025-12-31") -> dict[str, Any]:
  data = minimal_k3_data() | {"accounting_framework": framework}
  data["fiscal_period"] = data["fiscal_period"] | {"period_end": period_end}
  return data


@dataclass
class Files:
  """The company's versions, and what the templates were handed (`rendered`: framework, report, mode)."""

  company: ReportCompany
  rendered: list[tuple[str, dict[str, Any], str]] = field(default_factory=list)
  profile_reads: int = 0
  leases: list[str] = field(default_factory=list)

  @property
  def ctx(self) -> OperationContext:
    return OperationContext(session=self.company.session, company_id=self.company.company_id, user_id=self.company.user_id, log=structlog.get_logger())

  @property
  def period_id(self) -> str:
    return str(self.company.periods["2025"])

  async def lock_version(self, *slots: dict[str, Any], status: str = "ready_for_signature", data: dict[str, Any] | None = None) -> str:
    """A version with its signer slots in this order, signed where they have a signed_at: the version is signed once every one is."""
    session, version_id = self.company.session, uuid4()
    owner = {"company_id": self.company.company_id, "user_id": self.company.user_id, "fiscal_period_id": self.company.periods["2025"]}
    session.add(
      AnnualReportVersion(
        id=version_id,
        **owner,
        version_number=1,
        schema_version="1.0",
        framework="k2",
        status=status,
        report_data=data or report(),
        content_hash="a" * 64,
        finalized_at=None if status == "draft" else LOCKED,
      )
    )
    await session.flush()
    ids = [uuid4() for _ in slots]
    # Stored last first: only created_at gives the order.
    for index, slot in reversed(list(enumerate(slots))):
      created_at = LOCKED + timedelta(minutes=index)
      session.add(
        ArsredovisningSignatureRequest(
          id=ids[index], **owner, annual_report_version_id=version_id, role=slot["role"], signer_name=slot["signer_name"], created_at=created_at
        )
      )
      await session.flush()
    for slot_id, slot in zip(ids, slots, strict=True):
      if slot["signed_at"]:
        await session.execute(
          text("""
            UPDATE arsredovisning_signature_requests SET status = 'signed', signed_at = :at, signing_method = 'paper_original',
              evidence_reference = 'archive:1', evidence_recorded_at = :at,
              pateckning_opinion = :opinion, pateckning_firm_name = :firm WHERE id = :id
          """),
          {"id": slot_id, "at": slot["signed_at"], "opinion": slot.get("pateckning_opinion"), "firm": slot.get("pateckning_firm_name")},
        )
    session.expire_all()
    return str(version_id)

  async def answer_profile(self, **answers: Any) -> None:
    self.company.session.add(
      AnnualReportProfile(company_id=self.company.company_id, user_id=self.company.user_id, fiscal_period_id=self.company.periods["2025"], **answers)
    )
    await self.company.session.flush()

  async def pdf(self, version_id: str | None = None, *, lease: bool = False) -> Any:
    return await get_arsredovisning_pdf_file(self.ctx, {"fiscal_period_id": self.period_id, "version_id": version_id}, lease_live_read=lease)


@pytest_asyncio.fixture
async def company(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> ReportCompany:
  return await make_report_company(session, monkeypatch)


@pytest.fixture
def files(company: ReportCompany, monkeypatch: pytest.MonkeyPatch) -> Files:
  """The templates, the profile read and the SIE read lease watched."""
  watched = Files(company)

  def template(framework: str) -> Callable[..., Awaitable[bytes]]:
    async def render(data: Any, mode: str) -> bytes:
      watched.rendered.append((framework, data, mode))
      return b"%PDF-1.4"

    return render

  async def read_profile(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> Any:
    watched.profile_reads += 1
    return await get_annual_report_profile(session, company_id, fiscal_period_id)

  async def lease(_session: Any, _company_id: Any, purpose: str, read: Callable[[], Awaitable[Any]]) -> Any:
    watched.leases.append(purpose)
    return await read()

  monkeypatch.setattr(file_service, "render_arsredovisning_pdf", template("k2"))
  monkeypatch.setattr(file_service, "render_arsredovisning_k3_pdf", template("k3"))
  monkeypatch.setattr(file_service, "get_annual_report_profile", read_profile)
  monkeypatch.setattr("api.sie.service.with_sie_period_read", lease)
  return watched


class TestThePateckningOnALockedVersion:
  async def test_prints_none_on_a_version_without_a_revisor_slot_and_never_reads_the_profile(self, files: Files) -> None:
    version = await files.lock_version(BOARD, data=report() | {"auditor_pateckning": {"required": True, "firm_name": None, "opinion": None}})
    await files.answer_profile(auditor_report_required=True, auditor_firm_name="Revisionsbyrån AB", auditor_opinion="unmodified")
    outcome = await files.pdf(version)
    assert outcome.ok
    assert "auditor_pateckning" not in files.rendered[0][1]
    assert files.profile_reads == 0

  async def test_prints_the_pateckning_frozen_on_the_signed_revisor_slot_whatever_the_profile_says_now(self, files: Files) -> None:
    revisor = {
      "role": "Auktoriserad revisor",
      "signer_name": "Rita Revisor",
      "signed_at": AUDITED,
      "pateckning_opinion": "avstyrkt_br",
      "pateckning_firm_name": "Revisionsbyrån AB",
    }
    version = await files.lock_version(BOARD, revisor)
    await files.answer_profile(auditor_report_required=True, auditor_firm_name="Annan Byrå AB", auditor_opinion="unmodified")
    await files.pdf(version)
    _, data, mode = files.rendered[0]
    assert mode == "signing"
    assert data["auditor_pateckning"] == {"required": True, "firm_name": "Revisionsbyrån AB", "opinion": "avstyrkt_br"}
    assert files.profile_reads == 0

  async def test_reads_the_profile_while_the_revisor_slot_is_still_pending(self, files: Files) -> None:
    version = await files.lock_version(BOARD, {"role": "Godkänd revisor", "signer_name": "Rita Revisor", "signed_at": None})
    await files.answer_profile(auditor_report_required=True, auditor_opinion="modified")
    outcome = await get_arsredovisning_e_signing_pdf(files.ctx, files.period_id, version)
    assert outcome.data["filename"] == "arsredovisning-2025-12-31-for-signering.pdf"
    assert outcome.data["versionId"] == version
    _, data, mode = files.rendered[0]
    assert mode == "e_signing"
    assert data["auditor_pateckning"] == {"required": True, "firm_name": None, "opinion": "modified"}


class TestVersionPdf:
  async def test_carries_the_version_bound_signatures_in_the_order_they_were_added(self, files: Files) -> None:
    version = await files.lock_version(BOARD, {"role": "VD", "signer_name": "Anna Andersson", "signed_at": None})
    outcome = await files.pdf(version)
    assert files.rendered[0][1]["signatures"] == [
      {"role": "Styrelseledamot", "name": "Karl Karlsson", "signed_at": "2026-02-20T10:00:00+00:00"},
      {"role": "VD", "name": "Anna Andersson", "signed_at": None},
    ]
    assert outcome.data == {
      "filename": "arsredovisning-2025-12-31-utkast.pdf",
      "contentType": "application/pdf",
      "bytes": b"%PDF-1.4",
      "versionId": version,
    }

  async def test_a_signed_version_is_the_papperskopia_and_is_no_longer_signed_with_bankid(self, files: Files) -> None:
    version = await files.lock_version(BOARD)
    assert (await files.pdf(version)).data["filename"] == "arsredovisning-2025-12-31-papperskopia.pdf"
    assert (await get_arsredovisning_e_signing_pdf(files.ctx, files.period_id, version)).code == "SIGNING_SUBJECT_CHANGED"

  async def test_a_versionsutkast_renders_as_a_draft(self, files: Files) -> None:
    outcome = await files.pdf(await files.lock_version(status="draft"))
    assert files.rendered[0][2] == "draft"
    assert outcome.data["filename"].endswith("-utkast.pdf")

  async def test_picks_the_k3_template_and_sanitises_the_file_name(self, files: Files) -> None:
    outcome = await files.pdf(await files.lock_version(data=report("k3", period_end='2025-12-31"\r\nå')))
    assert files.rendered[0][0] == "k3"
    assert outcome.data["filename"] == "arsredovisning-2025-12-31____-utkast.pdf"

  async def test_answers_not_found_for_a_version_outside_the_period(self, files: Files) -> None:
    missing = str(uuid4())
    assert (await files.pdf(missing)).code == "NOT_FOUND"
    assert (await get_arsredovisning_e_signing_pdf(files.ctx, files.period_id, missing)).code == "NOT_FOUND"

  async def test_renders_the_real_document_without_a_lease(self, company: ReportCompany) -> None:
    # Nothing watched: the lease is still import_export's stub, which would raise.
    real = Files(company)
    outcome = await real.pdf(await real.lock_version(BOARD), lease=True)
    assert "Karl Karlsson" in "\n".join(pdf_page_texts(outcome.data["bytes"]))


class TestLivePdf:
  @pytest.fixture
  def model(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    model = {"report": report("k3"), "profile": {"auditor_report_required": True, "auditor_firm_name": "  ", "auditor_opinion": "modified"}}

    async def build(_session: Any, _company_id: Any, _period_id: str, *, stage: str, include_ixbrl: bool) -> dict[str, Any]:
      assert (stage, include_ixbrl) == ("draft", False)
      return model

    monkeypatch.setattr(closing, "build_canonical_annual_report", build)
    return model

  @pytest.mark.parametrize("lease", [True, False])
  async def test_renders_the_draft_with_the_profiles_pateckning(self, files: Files, model: dict[str, Any], lease: bool) -> None:
    outcome = await files.pdf(lease=lease)
    framework, data, mode = files.rendered[0]
    assert (framework, mode) == ("k3", "draft")
    assert data["auditor_pateckning"] == {"required": True, "firm_name": None, "opinion": "modified"}
    assert outcome.data["filename"] == "arsredovisning-2025-12-31-utkast.pdf"
    assert outcome.data["versionId"] is None
    assert files.leases == (["report_export"] if lease else [])

  @pytest.mark.parametrize(("message", "code"), [("Fiscal period Not Found", "PERIOD_NOT_FOUND"), ("boom", "UNKNOWN_ERROR")])
  async def test_a_failed_build_is_an_outcome(self, files: Files, monkeypatch: pytest.MonkeyPatch, message: str, code: str) -> None:
    async def build(*_args: Any, **_kwargs: Any) -> Any:
      raise ValueError(message)

    monkeypatch.setattr(closing, "build_canonical_annual_report", build)
    outcome = await files.pdf()
    assert (outcome.ok, outcome.code) == (False, code)
    assert (outcome.error is None) == (code == "PERIOD_NOT_FOUND")

  async def test_code_not_ported_yet_is_no_outcome(self, files: Files, monkeypatch: pytest.MonkeyPatch) -> None:
    async def build(*_args: Any, **_kwargs: Any) -> Any:
      raise PortStub("model.ts")

    monkeypatch.setattr(closing, "build_canonical_annual_report", build)
    with pytest.raises(PortStub):
      await files.pdf()


@dataclass
class Ixbrl:
  """What the faked input builders, rules and generator answer, and what they were asked."""

  input: dict[str, Any] | None
  document: dict[str, Any]
  issues: list[dict[str, str]] = field(default_factory=list)
  generation_error: Exception | None = None
  asked: list[Any] = field(default_factory=list)


@pytest.fixture
def ixbrl(monkeypatch: pytest.MonkeyPatch) -> Ixbrl:
  plant = Ixbrl(
    {"period": {"start": "2025-01-01", "end": "2025-12-31"}, "warnings": ["Känd varning"], "entry_point_id": "k2-ab-risbs-2024-09-12"},
    {"xhtml": "<html>å</html>", "warnings": []},
  )

  async def build(_session: Any, _company_id: Any, _period_id: str, *, proposed_dividend: Any = None) -> Any:
    plant.asked.append(("live", proposed_dividend))
    return plant.input

  async def of_version(_session: Any, _company_id: Any, _period_id: str, version_id: str) -> Any:
    plant.asked.append(("version", version_id))
    return plant.input

  def generate(_input: Any) -> Any:
    if plant.generation_error:
      raise plant.generation_error
    return plant.document

  monkeypatch.setattr(closing, "build_ixbrl_input", build)
  monkeypatch.setattr(closing, "get_version_ixbrl_input", of_version)
  monkeypatch.setattr(closing, "generate_ixbrl_document", generate)
  monkeypatch.setattr(closing, "run_preflight_checks", lambda _input: {"issues": list(plant.issues)})
  return plant


class TestIxbrlFile:
  async def test_a_live_document_holds_the_lease_and_takes_the_proposed_dividend(self, files: Files, ixbrl: Ixbrl) -> None:
    ixbrl.document["warnings"] = ["En siffra otaggad"]
    query: Any = {"fiscal_period_id": files.period_id, "proposed_dividend": 50_000.0}
    outcome = await get_arsredovisning_ixbrl_file(files.ctx, query, lease_live_read=True)
    assert outcome.data == {
      "filename": "arsredovisning-2025-12-31.xhtml",
      "contentType": "application/xhtml+xml; charset=utf-8",
      "bytes": "<html>å</html>".encode(),
      "versionId": None,
      "warningCount": 1,
    }
    assert ixbrl.asked == [("live", 50_000)]
    assert files.leases == ["report_export"]

  async def test_a_dividend_that_is_no_number_is_none(self, files: Files, ixbrl: Ixbrl) -> None:
    await validate_arsredovisning_ixbrl(files.ctx, {"fiscal_period_id": files.period_id, "proposed_dividend": float("nan")})
    assert ixbrl.asked == [("live", None)]

  async def test_a_version_is_read_without_the_lease(self, files: Files, ixbrl: Ixbrl) -> None:
    outcome = await get_arsredovisning_ixbrl_file(files.ctx, {"fiscal_period_id": files.period_id, "version_id": "v-1"}, lease_live_read=True)
    assert outcome.data["versionId"] == "v-1"
    assert ixbrl.asked == [("version", "v-1")]
    assert files.leases == []

  async def test_answers_not_found_without_an_input(self, files: Files, ixbrl: Ixbrl) -> None:
    ixbrl.input = None
    query: Any = {"fiscal_period_id": files.period_id, "version_id": "v-1"}
    assert (await get_arsredovisning_ixbrl_file(files.ctx, query, lease_live_read=False)).code == "NOT_FOUND"
    assert (await validate_arsredovisning_ixbrl(files.ctx, query)).code == "NOT_FOUND"


class TestIxbrlValidation:
  async def validate(self, files: Files, version_id: str | None = None) -> Any:
    outcome = await validate_arsredovisning_ixbrl(files.ctx, {"fiscal_period_id": files.period_id, "version_id": version_id})
    assert outcome.ok
    return outcome.data

  async def test_counts_the_rules_issues_and_the_generators_own_warnings(self, files: Files, ixbrl: Ixbrl) -> None:
    ixbrl.issues = [{"code": "1107", "severity": "error", "message": "Fel"}, {"code": "ACC-WARN", "severity": "warn", "message": "Känd varning"}]
    ixbrl.document["warnings"] = ["Känd varning", "En siffra otaggad"]
    assert await self.validate(files, "v-1") == {
      "ok": False,
      "issues": [*ixbrl.issues, {"code": "ACC-WARN", "severity": "warn", "message": "En siffra otaggad"}],
      "error_count": 1,
      "warning_count": 2,
      "generated_bytes": 15,
      "entry_point": "k2-ab-risbs-2024-09-12",
      "period": {"start": "2025-01-01", "end": "2025-12-31"},
      "annual_report_version_id": "v-1",
    }

  @pytest.mark.parametrize(("size", "refused"), [(MAX_IXBRL_BYTES - 1, False), (MAX_IXBRL_BYTES, True)])
  async def test_refuses_a_document_of_5_mb(self, files: Files, ixbrl: Ixbrl, size: int, refused: bool) -> None:
    ixbrl.document["xhtml"] = "x" * size
    result = await self.validate(files)
    assert result["ok"] is not refused
    assert result["generated_bytes"] == size
    assert result["issues"] == ([{"code": "5006", "severity": "error", "message": "Dokumentet överstiger Bolagsverkets maxstorlek 5 MB."}] if refused else [])

  async def test_a_document_that_cannot_be_generated_is_an_issue(self, files: Files, ixbrl: Ixbrl) -> None:
    ixbrl.generation_error = ValueError("Organisationsnumret saknas i företagsuppgifterna.")
    result = await self.validate(files)
    assert (result["ok"], result["generated_bytes"]) == (False, 0)
    message = "iXBRL-dokumentet kunde inte genereras: Organisationsnumret saknas i företagsuppgifterna."
    assert result["issues"] == [{"code": "ACC-GEN", "severity": "error", "message": message}]
