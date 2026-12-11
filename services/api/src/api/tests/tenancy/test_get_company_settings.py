"""getCompanySettings of src/lib/company/settings-service.ts (changed at f55bc8614): the settings.get read.

Accounted has no test of its own for it (src/lib/operations/company-settings.ts, its caller, is agent.api.07's); these
pin the pin's behaviour: the literal column list plus the three recent columns, NOT_FOUND with the resource, the
entity_type fallback, and a failed read logged and answered UNKNOWN_ERROR. The isMissingColumnError fallback is not
ported (the columns are in Fortknox's schema).
"""

from typing import Any
from uuid import UUID

import pytest
from api.companies import settings_service
from api.models.user import User
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class RecordingLog:
  def __init__(self) -> None:
    self.errors: list[tuple[str, dict[str, Any]]] = []

  def error(self, message: str, **fields: Any) -> None:
    self.errors.append((message, fields))


async def insert_settings(session: AsyncSession, company: UUID, user: User, entity_type: str | None = "aktiebolag") -> None:
  await session.execute(
    text(
      "INSERT INTO company_settings (company_id, user_id, entity_type, company_name, city, invoice_send_order, preliminary_tax_first_due_date) "
      + "VALUES (:c, :u, :e, 'Acme AB', 'Lund', ARRAY['email'], '2026-02-12')"
    ),
    {"c": company, "u": user.id, "e": entity_type},
  )


class TestGetCompanySettings:
  async def test_answers_the_read_columns_and_the_recent_ones(self, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_settings(session, company, user)
    outcome = await settings_service.get_company_settings(session, company, RecordingLog())
    assert outcome.ok
    assert set(outcome.data) == {*settings_service.SETTINGS_READ_COLUMNS, *settings_service.SETTINGS_RECENT_READ_COLUMNS}
    assert outcome.data["company_name"] == "Acme AB"
    assert outcome.data["city"] == "Lund"
    assert outcome.data["invoice_ocr_length_digit"] is False
    assert outcome.data["invoice_send_order"] == ["email"]
    assert str(outcome.data["preliminary_tax_first_due_date"]) == "2026-02-12"

  async def test_never_hands_out_internal_columns(self, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_settings(session, company, user)
    outcome = await settings_service.get_company_settings(session, company, RecordingLog())
    assert "company_id" not in outcome.data
    assert "user_id" not in outcome.data

  async def test_falls_back_to_the_company_entity_type(self, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_settings(session, company, user, entity_type=None)
    outcome = await settings_service.get_company_settings(session, company, RecordingLog())
    assert outcome.ok
    assert outcome.data["entity_type"] == "aktiebolag"

  async def test_answers_not_found_without_a_row(self, session: AsyncSession, company: UUID) -> None:
    outcome = await settings_service.get_company_settings(session, company, RecordingLog())
    assert not outcome.ok
    assert outcome.code == "NOT_FOUND"
    assert outcome.message_sv == "Inställningarna hittades inte."
    assert outcome.details == {"resource": "company_settings"}

  async def test_a_failed_read_is_logged_and_answers_unknown_error(
    self, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_settings(session, company, user)
    failure = ProgrammingError("SELECT", {}, Exception("boom"))

    async def failing_execute(*args: Any, **kwargs: Any) -> Any:
      raise failure

    monkeypatch.setattr(session, "execute", failing_execute)
    log = RecordingLog()
    outcome = await settings_service.get_company_settings(session, company, log)
    assert not outcome.ok
    assert outcome.code == "UNKNOWN_ERROR"
    assert outcome.error is failure
    assert [message for message, _ in log.errors] == ["company settings read failed"]
