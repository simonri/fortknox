"""The test kit of the underlag sweep: a company's migrated verifikat, invoices and archive in the real database, with the
providers' readers replaced. Accounted's suite mocked the database and the document service; here both are real, so the
period locks, the document triggers and the deliveries' constraints take part."""

from collections.abc import Callable
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.document_content import compute_sha256, deterministic_document_id
from api.migration_providers import bokio_attachments, fortnox_attachments, import_documents, provider_client, underlag_sources, visma_attachments
from api.migration_providers.fortnox_attachments import FortnoxBookingVoucher, FortnoxFileConnection, FortnoxFinancialYear
from api.migration_providers.provider_http import BinaryResource
from api.models.user import User
from api.tests.bookkeeping.documents_fakes import FakeBucket
from api.tests.bookkeeping.documents_fakes import bucket_fixture as bucket_fixture
from api.tests.fixtures.pg import Line, commit_checks, insert_company, insert_company_member, insert_fiscal_period, insert_lines
from api.tests.import_export.arcim import Fake, Fakes, LogSpy, insert_consent, insert_row, insert_token
from api.tests.invoicing import conftest as invoicing
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ORG_NUMBER = "556000-0001"
ACCOUNT = "5560000001"


def pdf(content: str = "underlag") -> bytes:
  return b"%PDF-1.7\n" + content.encode()


def pdf_resource(content: str = "underlag") -> BinaryResource:
  return BinaryResource(pdf(content), "application/pdf")


def connection(file_id: str, *, series: str = "A", number: int = 12, year: int = 3, name: str | None = "kvitto.pdf") -> FortnoxFileConnection:
  return FortnoxFileConnection(file_id, name, FortnoxBookingVoucher(series, number, year))


def counts(result: dict[str, Any], *keys: str) -> tuple[Any, ...]:
  return tuple(result[key] for key in keys)


class Underlag:
  """One company, its books and the source connection its underlag comes from."""

  def __init__(self, session: AsyncSession, user_id: UUID, company_id: UUID, bucket: FakeBucket, fakes: Fakes) -> None:
    self.session, self.user_id, self.company_id, self.bucket, self.fakes = session, user_id, company_id, bucket, fakes
    self.log = LogSpy()
    self.consent_id = ""
    self.provider = ""
    self._number = 0
    # What the sweep handed the document service, in order.
    self.uploads: list[tuple[dict[str, Any], dict[str, Any]]] = []

  # ── The books ──

  async def period(self, start: str, end: str) -> UUID:
    return await insert_fiscal_period(
      self.session, self.user_id, self.company_id, period_start=date.fromisoformat(start), period_end=date.fromisoformat(end), name=start
    )

  async def lock(self, start: str, *, closed: bool = True) -> None:
    await self.session.execute(
      text("UPDATE fiscal_periods SET locked_at = now(), is_closed = :closed WHERE company_id = :c AND period_start = :start"),
      {"closed": closed, "c": self.company_id, "start": date.fromisoformat(start)},
    )

  async def verifikat(self, series: str, number: int, day: str, *, legacy: bool = False) -> str:
    """A posted imported verifikat of source voucher `series``number`. `legacy`: from before imports owned their source
    vouchers, the only ones two live verifikat can share."""
    entry_id = uuid4()
    batch = (
      None
      if legacy
      else await insert_row(
        self.session,
        "sie_imports",
        company_id=self.company_id,
        user_id=self.user_id,
        filename="sie.se",
        file_hash=uuid4().hex,
        sie_type=4,
        status="completed",
      )
    )
    if legacy:
      await commit_checks(self.session)
      await self.session.execute(text("ALTER TABLE journal_entries DISABLE TRIGGER guard_sie_entry_provenance"))
    await self._entry(
      entry_id,
      day,
      series,
      f"'import', :series, :source, CAST(:batch AS uuid), {'NULL, NULL' if legacy else "0, repeat('a', 64)"}, NULL",
      {"source": number, "batch": batch},
      (Line("5010", debit_amount=100), Line("1930", credit_amount=100)),
    )
    if legacy:
      await commit_checks(self.session)
      await self.session.execute(text("ALTER TABLE journal_entries ENABLE TRIGGER guard_sie_entry_provenance"))
    return str(entry_id)

  async def reverse(self, entry_id: str, day: str) -> None:
    storno = uuid4()
    await self._entry(
      storno,
      day,
      "M",
      "'storno', NULL, NULL, NULL, NULL, NULL, CAST(:reverses AS uuid)",
      {"reverses": entry_id},
      (Line("1930", debit_amount=100), Line("5010", credit_amount=100)),
    )
    await self.session.execute(
      text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = CAST(:e AS uuid)"), {"s": storno, "e": entry_id}
    )

  async def _entry(self, entry_id: UUID, day: str, series: str, provenance: str, params: dict[str, Any], lines: tuple[Line, ...]) -> None:
    self._number += 1
    await self.session.execute(
      text(f"""
        INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, status,
                                     source_type, source_voucher_series, source_voucher_number, import_batch_id, source_ordinal,
                                     source_content_hash, reverses_id)
        SELECT :id, :u, :c, fp.id, :n, CAST(:series AS text), CAST(:day AS date), 'Verifikat', 'draft', {provenance}
        FROM fiscal_periods fp WHERE fp.company_id = :c AND CAST(:day AS date) BETWEEN fp.period_start AND fp.period_end
      """),
      {"id": entry_id, "u": self.user_id, "c": self.company_id, "n": self._number, "series": series, "day": date.fromisoformat(day), **params},
    )
    await insert_lines(self.session, entry_id, lines)
    await self.session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})

  async def attach(self, entry_id: str | None, content: bytes, *, own: bool = False, upload_source: str | None = None) -> str:
    """A document already in the archive; `own`: as an earlier run of this import stored it, unless the source differs."""
    sha256 = compute_sha256(content)
    document_id = deterministic_document_id(str(self.company_id), entry_id or "", sha256) if own else str(uuid4())
    await insert_row(
      self.session,
      "document_attachments",
      id=document_id,
      user_id=self.user_id,
      company_id=self.company_id,
      journal_entry_id=entry_id,
      storage_path=f"test/{document_id}.pdf",
      file_name="kvitto.pdf",
      file_size_bytes=len(content),
      mime_type="application/pdf",
      sha256_hash=sha256,
      upload_source=upload_source or ("api" if own else "file_upload"),
    )
    return document_id

  async def invoice(self, number: str, entry_id: str | None = None, *, status: str = "paid", source_id: str | None = None, account: str = ACCOUNT) -> str:
    """A customer invoice the migration imported, with its source record."""
    invoice_id = await invoicing.insert_invoice(
      self.session, self.company_id, self.user_id, status=status, invoice_number=number, journal_entry_id=UUID(entry_id) if entry_id else None
    )
    await insert_row(
      self.session,
      "migration_source_records",
      company_id=self.company_id,
      user_id=self.user_id,
      provider=self.provider,
      account_key=account,
      resource="salesInvoices",
      source_id=source_id or number,
      target_id=invoice_id,
    )
    return str(invoice_id)

  async def documents(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(
      text("""
        SELECT CAST(id AS text) AS id, CAST(journal_entry_id AS text) AS entry, file_name, mime_type, upload_source, link_basis, link_evidence
        FROM document_attachments WHERE company_id = :c ORDER BY file_name, id
      """),
      {"c": self.company_id},
    )
    return [dict(row) for row in rows.mappings()]

  async def rows(self, sql: str) -> list[dict[str, Any]]:
    return [dict(row) for row in (await self.session.execute(text(sql), {"c": self.company_id})).mappings()]

  # ── The source ──

  async def connect(self, provider: str, *tokens: str) -> None:
    """An accepted connection; each token is what one resolve_consent hands out, the last one standing."""
    self.provider = provider
    self.consent_id = await insert_consent(self.session, self.company_id, provider=provider, org_number=ORG_NUMBER)
    await insert_token(self.session, self.consent_id, provider)
    self.tokens(*(tokens or ("token",)))

  def tokens(self, *tokens: str) -> None:
    resolved = [{"consent": {"provider": self.provider, "org_number": ORG_NUMBER}, "accessToken": t, "providerCompanyId": "co"} for t in tokens]
    self.resolve.once, self.resolve.answer = list(resolved[:-1]), resolved[-1]

  @property
  def resolve(self) -> Fake:
    return self.fakes.resolve_consent

  async def sweep(self, **options: Any) -> dict[str, Any]:
    return await import_documents.import_provider_documents(
      self.session, company_id=str(self.company_id), user_id=str(self.user_id), consent_id=self.consent_id, **options
    )

  @property
  def linked_to(self) -> list[Any]:
    return [metadata.get("journal_entry_id") for _, metadata in self.uploads]

  @property
  def uploaded_names(self) -> list[str]:
    return [file["name"] for file, _ in self.uploads]


@pytest_asyncio.fixture
async def bare(session: AsyncSession, user: User, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch) -> Underlag:
  """The company and the connection, the providers' own readers left real."""
  kit = Underlag(session, user.id, await make_company(session, user), bucket, Fakes(monkeypatch))
  kit.fakes.patch(provider_client, "resolve_consent")
  monkeypatch.setattr(import_documents, "log", kit.log)
  monkeypatch.setattr(underlag_sources, "log", kit.log)
  store = import_documents.upload_document

  async def upload(session: AsyncSession, user_id: Any, company_id: Any, file: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    kit.uploads.append((file, metadata))
    return await store(session, user_id, company_id, file, metadata)

  monkeypatch.setattr(import_documents, "upload_document", upload)
  return kit


@pytest_asyncio.fixture
async def underlag(bare: Underlag) -> Underlag:
  """`bare` with every provider reader replaced: an empty register until a test fills it."""
  fakes = bare.fakes
  fakes.patch(bokio_attachments, "fetch_bokio_uploads", [])
  fakes.patch(bokio_attachments, "fetch_bokio_voucher_index", {})
  fakes.patch(bokio_attachments, "download_bokio_upload", pdf_resource())
  fakes.patch(fortnox_attachments, "fetch_fortnox_financial_years", [FortnoxFinancialYear(3, "2021-02-04", "2021-12-31")])
  fakes.patch(fortnox_attachments, "fetch_fortnox_file_connections", [])
  fakes.patch(fortnox_attachments, "fetch_fortnox_supplier_invoice_file_connections", [])
  fakes.patch(fortnox_attachments, "download_fortnox_archive_file", pdf_resource())
  fakes.patch(fortnox_attachments, "fetch_fortnox_invoice_booking_voucher")
  fakes.patch(fortnox_attachments, "fetch_fortnox_invoice_preview", pdf_resource("preview"))
  fakes.patch(visma_attachments, "fetch_visma_invoice_pdf", pdf_resource("visma"))
  return bare


async def second_company(kit: Underlag) -> UUID:
  """Another company of the same user, for rows the sweep must not read."""
  company_id = await insert_company(kit.session, kit.user_id, name="Annat AB")
  await insert_company_member(kit.session, company_id, kit.user_id)
  return company_id


def ticking(clock: list[float], cost: float, content: Callable[[], str]) -> Callable[..., BinaryResource]:
  """A download that costs `cost` ms of the injected clock."""

  def download(*_args: Any) -> BinaryResource:
    clock[0] += cost
    return pdf_resource(content())

  return download
