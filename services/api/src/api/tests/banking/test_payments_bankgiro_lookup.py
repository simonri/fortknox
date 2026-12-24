"""Port of src/lib/payments/__tests__/bankgiro-lookup.test.ts (18): api.transactions.payments.bankgiro_lookup. The flag gates
every call, the cache spares a second fee, Connect's typed answers map through, and nothing raises for a provider failure.
Connect's round trip and the sandbox check are other modules', faked; the organisationsnummer is read from the real company."""

import dataclasses
from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.mcp import service as connector
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.settings import settings
from api.tests.banking.connect_fakes import _request_issue
from api.transactions.operation_context import OperationContext
from api.transactions.payments import bankgiro_lookup
from api.transactions.payments.bankgiro_lookup import (
  BANKGIRO_LOOKUP_CACHE_TTL_MS,
  bankgiro_lookup_enabled,
  bankgiro_lookup_open,
  lookup_company_giro_numbers,
  lookup_creditor_name,
  reset_bankgiro_lookup_cache,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UPSTREAM = {"baseUrl": "https://connect.example.se/api/connect/payments", "key": "gnubok_ck_test"}
FOUND = {"available": True, "creditorName": "Derome Bygg AB", "ocrValid": True, "warnings": []}
GIRO = {"giro": "5050-1055", "type": "bankgiro"}
CLOSED = {"enabled": False}


def unavailable(reason: str) -> dict[str, Any]:
  return {"enabled": True, "available": False, "reason": reason}


class Log:
  def __init__(self) -> None:
    self.warnings: list[tuple[str, dict[str, Any]]] = []

  def warning(self, message: str, **fields: Any) -> None:
    self.warnings.append((message, fields))


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.monkeypatch = session, company, monkeypatch
    self.log = Log()
    self.ctx = OperationContext(session=session, company_id=company, user_id=user.id, log=self.log)  # type: ignore[arg-type]
    self.upstream: dict[str, str] | None = UPSTREAM
    self.sandbox = False
    self.signer: str | None = "199001011239"
    self.signers_asked = 0
    self.answer: Any = FOUND
    self.calls: list[dict[str, Any]] = []

  def flag(self, value: str) -> None:
    self.monkeypatch.setattr(settings, "OPENPAYMENTS_BANKGIRO_LOOKUP", value)

  async def org_number(self, value: str | None) -> None:
    await self.session.execute(text("UPDATE company_settings SET org_number = :o WHERE company_id = :c"), {"o": value, "c": self.company})
    await self.session.execute(text("UPDATE companies SET org_number = NULL WHERE id = :c"), {"c": self.company})

  async def call(self, **options: Any) -> Any:
    self.calls.append(options)
    if isinstance(self.answer, Exception):
      raise self.answer
    return self.answer


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  world = World(session, company, user, monkeypatch)

  async def signer(*_: Any) -> str | None:
    world.signers_asked += 1
    return world.signer

  async def sandbox(*_: Any) -> bool:
    return world.sandbox

  monkeypatch.setattr(connector, "call_connector_operation", world.call)
  monkeypatch.setattr(connector, "payments_connector_mode", lambda: world.upstream)
  monkeypatch.setattr(bankgiro_lookup, "signer_personal_number_on_file", signer)
  monkeypatch.setattr(onboarding_service, "is_sandbox_company", sandbox)
  await session.execute(text("INSERT INTO company_settings (company_id, user_id) VALUES (:c, :u) ON CONFLICT DO NOTHING"), {"c": company, "u": user.id})
  await world.org_number("559538-6219")
  world.flag("true")
  return world


@pytest.fixture(autouse=True)
def _cache() -> Iterator[None]:
  reset_bankgiro_lookup_cache()
  yield
  reset_bankgiro_lookup_cache()


class TestBankgiroLookupEnabled:
  async def test_is_on_only_when_the_flag_is_exactly_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
    for value, on in {"": False, "1": False, "TRUE": False, " true ": True, "true": True}.items():
      monkeypatch.setattr(settings, "OPENPAYMENTS_BANKGIRO_LOOKUP", value)
      assert bankgiro_lookup_enabled() is on, value

  async def test_is_off_by_default_in_the_environment(self) -> None:
    assert type(settings).model_fields["OPENPAYMENTS_BANKGIRO_LOOKUP"].default == ""


class TestBankgiroLookupOpen:
  async def test_needs_the_flag_a_connector_key_and_a_company_outside_the_sandbox_and_asks_no_provider(self, world: World) -> None:
    assert await bankgiro_lookup_open(world.ctx) is True
    world.flag("")
    assert await bankgiro_lookup_open(world.ctx) is False
    world.flag("true")
    world.upstream = None
    assert await bankgiro_lookup_open(world.ctx) is False
    world.upstream = UPSTREAM
    world.sandbox = True
    assert await bankgiro_lookup_open(world.ctx) is False
    assert world.calls == []


class TestLookupCreditorName:
  async def test_answers_enabled_false_and_never_calls_connect_while_the_flag_is_off(self, world: World) -> None:
    world.flag("")
    assert await lookup_creditor_name(world.ctx, {**GIRO, "ocr": "4400112233"}) == CLOSED
    assert (world.calls, world.signers_asked) == ([], 0)

  async def test_answers_enabled_false_without_a_connector_key_and_for_a_sandbox_company(self, world: World) -> None:
    world.upstream = None
    assert await lookup_creditor_name(world.ctx, GIRO) == CLOSED
    world.upstream = UPSTREAM
    world.sandbox = True
    assert await lookup_creditor_name(world.ctx, GIRO) == CLOSED
    assert world.calls == []

  async def test_sends_the_operation_with_the_company_as_party_the_giro_as_digits_and_the_ocr_cleaned(self, world: World) -> None:
    result = await lookup_creditor_name(world.ctx, {**GIRO, "ocr": "4400 1122 33"})
    assert result == {"enabled": True, "available": True, "creditorName": "Derome Bygg AB", "ocrValid": True, "warnings": []}
    [options] = world.calls
    assert options["operation"] == "payments.lookupCreditor"
    assert options["definition"] is connector.PAYMENTS_OPERATIONS["lookupCreditor"]
    assert options["upstream"] is UPSTREAM
    assert options["company_id"] == str(world.company)
    assert options["body"] == {
      "party": {"orgNumber": "5595386219", "signerPersonalNumber": "199001011239"},
      "giroNumber": "50501055",
      "giroType": "BANKGIRO",
      "ocrRef": "4400112233",
    }
    assert _request_issue(options["body"]) is None

  async def test_sends_the_invoice_reference_cut_to_25_characters_when_there_is_no_ocr_and_a_plusgiro_as_plusgiro(self, world: World) -> None:
    await world.org_number("16559538-6219")
    world.signer = None
    world.answer = {**FOUND, "ocrValid": None}
    await lookup_creditor_name(world.ctx, {"giro": "123456-6", "type": "plusgiro", "ocr": "not an ocr", "invoiceRef": " INV-2026-000123456789012345678 "})
    assert world.calls[0]["body"] == {
      "party": {"orgNumber": "5595386219", "signerPersonalNumber": None},
      "giroNumber": "1234566",
      "giroType": "PLUSGIRO",
      "invoiceRef": "INV-2026-0001234567890123",
    }

  async def test_refuses_a_giro_that_fails_its_check_digit_before_any_call(self, world: World) -> None:
    assert await lookup_creditor_name(world.ctx, {"giro": "5050-1056", "type": "bankgiro"}) == unavailable("invalid_number")
    assert await lookup_creditor_name(world.ctx, {"giro": "1234568", "type": "plusgiro"}) == unavailable("invalid_number")
    assert world.calls == []

  async def test_asks_nothing_for_a_valid_plusgiro_shorter_than_the_provider_takes(self, world: World) -> None:
    assert await lookup_creditor_name(world.ctx, {"giro": "45-5", "type": "plusgiro"}) == unavailable("provider_refused")
    assert world.calls == []

  async def test_answers_org_number_missing_when_the_company_has_no_organisationsnummer(self, world: World) -> None:
    await world.org_number(None)
    assert await lookup_creditor_name(world.ctx, GIRO) == unavailable("org_number_missing")
    assert world.calls == []

  async def test_passes_the_typed_unavailable_reasons_through(self, world: World) -> None:
    for reason in ("premium_not_enabled", "not_found", "provider_refused"):
      reset_bankgiro_lookup_cache()
      world.answer = {"available": False, "reason": reason}
      assert await lookup_creditor_name(world.ctx, GIRO) == unavailable(reason)

  async def test_never_raises_a_connect_failure_is_provider_refused_logged(self, world: World) -> None:
    message = "Connector payments.lookupCreditor: could not reach the service"
    world.answer = connector.ConnectorCallError(message, code="CONNECTOR_UNREACHABLE", retryable=True)
    assert await lookup_creditor_name(world.ctx, GIRO) == unavailable("provider_refused")
    assert world.log.warnings == [("bankgiro lookup: Connect did not answer", {"type": "bankgiro", "err": message})]

  async def test_caches_a_found_name_per_company_giro_and_ocr_for_ten_minutes_and_a_not_found_never_a_provider_refusal(self, world: World) -> None:
    clock = [1_000_000.0]

    async def ask(**changes: Any) -> int:
      await lookup_creditor_name(world.ctx, {**GIRO, **changes}, now=lambda: clock[0])
      return len(world.calls)

    assert await ask(ocr="4400112233") == 1
    assert await ask(giro="50501055", ocr="4400112233") == 1
    # Another OCR is another question.
    assert await ask(ocr="12") == 2
    # Expired: asked again.
    clock[0] += BANKGIRO_LOOKUP_CACHE_TTL_MS + 1
    assert await ask(ocr="4400112233") == 3

    reset_bankgiro_lookup_cache()
    world.answer = {"available": False, "reason": "not_found"}
    assert [await ask(), await ask()] == [4, 4]

    reset_bankgiro_lookup_cache()
    world.answer = {"available": False, "reason": "provider_refused"}
    assert [await ask(), await ask()] == [5, 6]

  async def test_keeps_the_cache_per_company(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def org_number(*_: Any) -> str:
      return "5595386219"

    monkeypatch.setattr(bankgiro_lookup, "company_org_number", org_number)
    await lookup_creditor_name(world.ctx, GIRO)
    await lookup_creditor_name(dataclasses.replace(world.ctx, company_id=uuid4()), GIRO)
    assert len(world.calls) == 2


class TestLookupCompanyGiroNumbers:
  async def test_answers_enabled_false_while_the_flag_is_off_and_never_calls_connect(self, world: World) -> None:
    world.flag("")
    assert await lookup_company_giro_numbers(world.ctx) == CLOSED
    assert world.calls == []

  async def test_asks_for_the_companys_registered_giro_numbers_and_passes_them_through(self, world: World) -> None:
    giros = [{"number": "5050-1055", "type": "bankgiro", "name": "Derome Bygg AB"}, {"number": "123456-7", "type": "plusgiro", "name": None}]
    world.answer = {"available": True, "giroNumbers": giros}
    assert await lookup_company_giro_numbers(world.ctx) == {"enabled": True, "available": True, "giroNumbers": giros}
    [options] = world.calls
    assert options["operation"] == "payments.lookupGiroNumbers"
    assert options["definition"] is connector.PAYMENTS_OPERATIONS["lookupGiroNumbers"]
    assert options["body"] == {"party": {"orgNumber": "5595386219", "signerPersonalNumber": "199001011239"}}

  async def test_caches_the_answer_per_company_and_never_raises(self, world: World) -> None:
    world.answer = {"available": True, "giroNumbers": []}
    await lookup_company_giro_numbers(world.ctx)
    await lookup_company_giro_numbers(world.ctx)
    assert len(world.calls) == 1

    reset_bankgiro_lookup_cache()
    world.answer = RuntimeError("boom")
    assert await lookup_company_giro_numbers(world.ctx) == unavailable("provider_refused")

  async def test_answers_org_number_missing_without_a_call_when_the_company_has_no_organisationsnummer(self, world: World) -> None:
    await world.org_number(None)
    assert await lookup_company_giro_numbers(world.ctx) == unavailable("org_number_missing")
    assert world.calls == []
