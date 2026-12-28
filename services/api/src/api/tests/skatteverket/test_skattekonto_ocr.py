"""Port of src/lib/skatteverket/__tests__/skattekonto-ocr.test.ts (15 cases), with real extension_data rows for the snapshot; the
reported saldo has no case of its own there."""

import json
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common.invariants.org_number import FilingIdentityError
from api.models.user import User
from api.payment_files.luhn import luhn_validate
from api.skatteverket.skattekonto_ocr import SKATTEKONTO_BANKGIRO, generate_skattekonto_ocr, read_reported_skattekonto_saldo, resolve_skattekonto_ocr
from api.tests.banking.ingest_world import failing_statement
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class TestGenerateSkattekontoOcr:
  def test_produces_the_13_digit_ocr_skatteverket_prints_for_an_ab(self) -> None:
    # Ground truth from Skatteverket for org 554466-8808: the reference their e-service prints is the twelve-digit form plus a check digit,
    # not the ten-digit one.
    assert generate_skattekonto_ocr("554466-8808", "aktiebolag") == "1655446688087"

  def test_prefixes_an_organisationsnummer_with_16_and_appends_a_luhn_check_digit(self) -> None:
    ocr = generate_skattekonto_ocr("556012-3456", "aktiebolag")
    assert len(ocr) == 13
    assert ocr.startswith("165560123456")
    assert luhn_validate(ocr)

  def test_accepts_org_number_without_dash_and_with_spaces(self) -> None:
    canonical = generate_skattekonto_ocr("556012-3456", "aktiebolag")
    assert generate_skattekonto_ocr("5560123456", "aktiebolag") == canonical
    assert generate_skattekonto_ocr("556012 3456", "aktiebolag") == canonical

  def test_keeps_the_century_for_an_enskild_firma_personnummer(self) -> None:
    ocr = generate_skattekonto_ocr("19880225-1234", "enskild_firma")
    assert len(ocr) == 13
    assert ocr.startswith("198802251234")
    assert luhn_validate(ocr)

  def test_derives_the_century_for_a_10_digit_personnummer(self) -> None:
    assert generate_skattekonto_ocr("880225-1234", "enskild_firma") == generate_skattekonto_ocr("198802251234", "enskild_firma")

  def test_does_not_give_an_enskild_firma_the_organisationsnummer_prefix(self) -> None:
    assert not generate_skattekonto_ocr("880225-1234", "enskild_firma").startswith("16")

  def test_refuses_a_personnummer_on_an_aktiebolag(self) -> None:
    with pytest.raises(FilingIdentityError):
      generate_skattekonto_ocr("880225-1234", "aktiebolag")

  @pytest.mark.parametrize("malformed", ["123", "", "abcdefghij"])
  def test_rejects_malformed_numbers(self, malformed: str) -> None:
    with pytest.raises(Exception, match="Ogiltigt"):
      generate_skattekonto_ocr(malformed, "aktiebolag")

  def test_exports_the_correct_bankgiro_for_skattekontot(self) -> None:
    assert SKATTEKONTO_BANKGIRO == "5050-1055"


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  return await make_company(session, user)


async def snapshot(session: AsyncSession, company_id: UUID, user: User, value: Any) -> None:
  await session.execute(
    text("""INSERT INTO extension_data (user_id, company_id, extension_id, key, value)
            VALUES (:u, :c, 'skatteverket', 'skattekonto_balance_snapshot', CAST(:v AS jsonb))"""),
    {"u": user.id, "c": company_id, "v": json.dumps(value)},
  )


@pytest.mark.asyncio
class TestResolveSkattekontoOcr:
  async def test_prefers_the_ocr_skatteverket_reported_on_the_saldo(self, session: AsyncSession, user: User, company: UUID) -> None:
    other = await make_company(session, user, active=False)
    await snapshot(session, other, user, {"saldo": {"ocrNummer": "1655446688087"}})
    await snapshot(session, company, user, {"saldo": {"ocrNummer": "1948040320946"}, "fetchedAt": 1})
    assert await resolve_skattekonto_ocr(session, company, "556012-3456", "aktiebolag") == "1948040320946"

  async def test_strips_separators_from_the_reported_ocr(self, session: AsyncSession, user: User, company: UUID) -> None:
    await snapshot(session, company, user, {"saldo": {"ocrNummer": "16 5544668808 7"}})
    assert await resolve_skattekonto_ocr(session, company, "556012-3456", "aktiebolag") == "1655446688087"

  async def test_falls_back_when_no_snapshot_is_cached(self, session: AsyncSession, company: UUID) -> None:
    assert await resolve_skattekonto_ocr(session, company, "554466-8808", "aktiebolag") == "1655446688087"

  @pytest.mark.parametrize(
    "cached",
    ["1655446688086", "1" * 26, "0" * 26, "0", 1948040320946, None],
    ids=["bad-luhn", "too-long", "too-long-valid-luhn", "too-short", "number", "null"],
  )
  async def test_falls_back_when_the_cached_ocr_cannot_be_printed(self, session: AsyncSession, user: User, company: UUID, cached: Any) -> None:
    await snapshot(session, company, user, {"saldo": {"ocrNummer": cached}})
    assert await resolve_skattekonto_ocr(session, company, "554466-8808", "aktiebolag") == "1655446688087"

  async def test_falls_back_when_the_snapshot_read_errors(self, session: AsyncSession, user: User, company: UUID) -> None:
    await snapshot(session, company, user, {"saldo": {"ocrNummer": "1948040320946"}})
    async with failing_statement(session, "FROM extension_data"):
      assert await resolve_skattekonto_ocr(session, company, "554466-8808", "aktiebolag") == "1655446688087"


@pytest.mark.asyncio
class TestReadReportedSkattekontoSaldo:
  @pytest.mark.parametrize(
    ("value", "expected"),
    [
      ({"saldo": {"saldoSkatteverket": 5000}, "fetchedAt": 1792044000000}, {"saldo": Decimal(5000), "fetched_at": "2026-10-15T06:00:00.000Z"}),
      ({"saldo": {"saldoSkatteverket": "-12.5"}, "fetchedAt": "x"}, {"saldo": Decimal("-12.5"), "fetched_at": None}),
      ({"saldo": {"saldoSkatteverket": None}, "fetchedAt": 1}, None),
      ({"saldo": {"saldoSkatteverket": "abc"}}, None),
      ({"saldo": {}}, None),
      ({}, None),
    ],
  )
  async def test_reads_the_saldo_and_when_it_was_fetched(
    self, session: AsyncSession, user: User, company: UUID, value: Any, expected: dict[str, Any] | None
  ) -> None:
    await snapshot(session, company, user, value)
    assert await read_reported_skattekonto_saldo(session, company) == expected

  async def test_none_without_a_snapshot(self, session: AsyncSession, company: UUID) -> None:
    assert await read_reported_skattekonto_saldo(session, company) is None
