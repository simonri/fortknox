"""Port of src/lib/email/__tests__/invoice-sender.test.ts. The Supabase mock becomes real company_sending_domains rows;
hasCapability (tenancy's entitlements, a stub) stays a fake, as the TS mocked it."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import pytest
from api.companies import service as companies
from api.mailer.invoice_sender import InvoiceSenderIdentity, build_sender_address, resolve_invoice_sender, sender_from_row
from api.models.tenancy import CompanySendingDomain
from api.settings import settings
from api.tests.fixtures.pg import insert_company, insert_user
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass
class Row:
  domain: str = "hansbolag.example"
  status: str = "verified"
  enabled: bool = True
  sender_local_part: str = "faktura"
  sender_name: str | None = None


VERIFIED_ROW = Row()


class FakeHasCapability:
  def __init__(self) -> None:
    self.result: bool = False
    self.error: BaseException | None = None
    self.calls: list[tuple[Any, ...]] = []

  async def __call__(self, session: AsyncSession, company_id: Any, capability: str) -> bool:
    self.calls.append((session, company_id, capability))
    if self.error is not None:
      raise self.error
    return self.result


@pytest.fixture
def has_capability(monkeypatch: pytest.MonkeyPatch) -> FakeHasCapability:
  fake = FakeHasCapability()
  monkeypatch.setattr(companies, "has_capability", fake)
  return fake


async def _company(session: AsyncSession) -> UUID:
  return await insert_company(session, await insert_user(session))


async def _insert_row(session: AsyncSession, company_id: UUID, row: Row) -> None:
  session.add(
    CompanySendingDomain(
      company_id=company_id,
      domain=row.domain,
      status=row.status,
      enabled=row.enabled,
      sender_local_part=row.sender_local_part,
      sender_name=row.sender_name,
    )
  )
  await session.flush()


class TestBuildSenderAddress:
  def test_joins_local_part_and_domain(self) -> None:
    assert build_sender_address("faktura", "hansbolag.example") == "faktura@hansbolag.example"


class TestSenderFromRow:
  def test_uses_the_company_name_when_no_sender_name_is_stored(self) -> None:
    assert sender_from_row(VERIFIED_ROW, "Hans Bolag AB") == InvoiceSenderIdentity(name="Hans Bolag AB", address="faktura@hansbolag.example")

  def test_prefers_an_explicit_sender_name(self) -> None:
    row = Row(sender_name="Hans Bolag Ekonomi")
    assert sender_from_row(row, "Hans Bolag AB") == InvoiceSenderIdentity(name="Hans Bolag Ekonomi", address="faktura@hansbolag.example")

  def test_never_sends_as_a_reserved_platform_domain_or_a_malformed_domain_even_from_a_verified_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "MAIL_FROM", "noreply@platform.example")
    assert sender_from_row(Row(domain="platform.example"), "X") is None
    assert sender_from_row(Row(domain="mail.platform.example"), "X") is None
    assert sender_from_row(Row(domain="not a host"), "X") is None
    assert sender_from_row(VERIFIED_ROW, "X") == InvoiceSenderIdentity(name="X", address="faktura@hansbolag.example")

  def test_returns_none_for_missing_unverified_paused_or_nameless_rows(self) -> None:
    assert sender_from_row(None, "X") is None
    assert sender_from_row(Row(status="pending"), "X") is None
    assert sender_from_row(Row(status="failed"), "X") is None
    assert sender_from_row(Row(enabled=False), "X") is None
    assert sender_from_row(VERIFIED_ROW, "   ") is None
    assert sender_from_row(VERIFIED_ROW, None) is None


class TestResolveInvoiceSender:
  @pytest.mark.asyncio
  async def test_returns_none_and_skips_the_entitlement_check_when_the_company_has_no_verified_row(
    self, session: AsyncSession, has_capability: FakeHasCapability
  ) -> None:
    company_id = await _company(session)
    # Only verified + enabled rows are ever read: a pending row and a paused verified row both count as none.
    await _insert_row(session, company_id, Row(status="pending"))
    assert await resolve_invoice_sender(session, company_id, "Hans Bolag AB") is None
    other = await _company(session)
    await _insert_row(session, other, Row(domain="paused.example", enabled=False))
    assert await resolve_invoice_sender(session, other, "Hans Bolag AB") is None
    assert has_capability.calls == []

  @pytest.mark.asyncio
  async def test_returns_the_sender_when_the_row_is_verified_and_the_company_holds_the_grant(
    self, session: AsyncSession, has_capability: FakeHasCapability
  ) -> None:
    company_id = await _company(session)
    await _insert_row(session, company_id, VERIFIED_ROW)
    has_capability.result = True
    result = await resolve_invoice_sender(session, company_id, "Hans Bolag AB")
    assert result == InvoiceSenderIdentity(name="Hans Bolag AB", address="faktura@hansbolag.example")
    assert [(c[1], c[2]) for c in has_capability.calls] == [(company_id, "custom_sender_domain")]

  @pytest.mark.asyncio
  async def test_falls_back_to_the_platform_sender_when_the_grant_has_lapsed(self, session: AsyncSession, has_capability: FakeHasCapability) -> None:
    company_id = await _company(session)
    await _insert_row(session, company_id, VERIFIED_ROW)
    has_capability.result = False
    assert await resolve_invoice_sender(session, company_id, "Hans Bolag AB") is None

  @pytest.mark.asyncio
  async def test_never_raises_a_read_error_or_a_raised_entitlement_check_yields_none(
    self, session: AsyncSession, has_capability: FakeHasCapability, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id = await _company(session)
    await _insert_row(session, company_id, VERIFIED_ROW)

    async def boom(*_args: Any, **_kwargs: Any) -> Any:
      raise RuntimeError("boom")

    with monkeypatch.context() as patch:
      patch.setattr(session, "execute", boom)
      assert await resolve_invoice_sender(session, company_id, "X") is None

    has_capability.error = RuntimeError("network")
    assert await resolve_invoice_sender(session, company_id, "X") is None
