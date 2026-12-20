"""Port of src/lib/bookkeeping/__tests__/template-skattekonto-account.test.ts (5 cases): the company's skattekonto
account for a template, read only when the template names the skattekonto (1630), the ledger's answer to the bank side's
categorize and bulk-book doors (PH 175).

The TS mocked the company_skattekonto_account RPC; here an enskild firma that keeps its skattekonto on 2012 answers the
real read (api.skatteverket.service.resolve_skattekonto_account), and the reads are counted on the connection.
templateSkattekontoAccountFor is booking-templates.ts at f55bc8614 (bookkeeping.delta.18) and
libraryLinesForCompanySkattekonto template-library.ts (bookkeeping.delta.22), so the cases are behind those pins.
"""

import importlib
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.booking_templates import get_template_by_id
from api.tests.port_manifest import behind_pin
from api.tests.tenancy.conftest import make_company
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TEMPLATES_HEAD = behind_pin("files", "src/lib/bookkeeping/booking-templates.ts", "templateSkattekontoAccountFor")
LIBRARY_HEAD = behind_pin("files", "src/lib/bookkeeping/template-library.ts", "libraryLinesForCompanySkattekonto")


async def template_skattekonto_account_for(session: Any, company_id: Any, template: Any) -> Any:
  return await importlib.import_module("api.bookkeeping.booking_templates").template_skattekonto_account_for(session, company_id, template)


async def library_lines_for_company_skattekonto(session: Any, company_id: Any, lines: Any) -> Any:
  return await importlib.import_module("api.bookkeeping.template_library").library_lines_for_company_skattekonto(session, company_id, lines)


def line(account: str, side: str) -> dict[str, Any]:
  return {"account": account, "label": account, "side": side, "type": "business", "ratio": 1}


@contextmanager
def account_reads(connection: Any) -> Iterator[list[Any]]:
  """The company each read of the skattekonto account was made for."""
  seen: list[Any] = []

  def on_execute(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
    if "skattekonto_account" in statement:
      seen.append(parameters)

  event.listen(connection, "before_cursor_execute", on_execute)
  try:
    yield seen
  finally:
    event.remove(connection, "before_cursor_execute", on_execute)


@pytest_asyncio.fixture
async def firm(session: AsyncSession, user: Any) -> UUID:
  """An enskild firma that keeps its skattekonto on 2012."""
  company_id = await make_company(session, user, entity_type="enskild_firma")
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, entity_type, skattekonto_account) VALUES (:c, :u, 'enskild_firma', '2012')
      ON CONFLICT (company_id) DO UPDATE SET entity_type = 'enskild_firma', skattekonto_account = '2012'
    """),
    {"c": company_id, "u": user.id},
  )
  return company_id


class _Refusing:
  """A session whose every use fails."""

  def begin_nested(self) -> Any:
    raise RuntimeError("boom")


class TestTemplateSkattekontoAccountFor:
  @TEMPLATES_HEAD
  async def test_reads_the_companys_account_for_a_template_that_names_1630(self, session: AsyncSession, firm: UUID) -> None:
    with account_reads((await session.connection()).sync_connection) as reads:
      assert await template_skattekonto_account_for(session, firm, get_template_by_id("financial_tax_account")) == "2012"
    assert len(reads) == 1
    assert str(firm) in str(reads[0])

  @TEMPLATES_HEAD
  async def test_reads_nothing_for_a_template_that_does_not(self, session: AsyncSession, firm: UUID) -> None:
    with account_reads((await session.connection()).sync_connection) as reads:
      assert await template_skattekonto_account_for(session, firm, {"debit_account": "6110", "credit_account": "1930"}) is None
    assert reads == []

  @TEMPLATES_HEAD
  async def test_throws_when_the_account_cannot_be_read(self) -> None:
    with pytest.raises(RuntimeError, match=r"^Kunde inte läsa skattekontots konto: boom$"):
      await template_skattekonto_account_for(_Refusing(), "company-1", get_template_by_id("financial_tax_account"))


class TestLibraryLinesForCompanySkattekonto:
  @LIBRARY_HEAD
  async def test_books_the_lines_1630_on_the_companys_account(self, session: AsyncSession, firm: UUID) -> None:
    with account_reads((await session.connection()).sync_connection) as reads:
      out = await library_lines_for_company_skattekonto(session, firm, [line("1630", "debit"), line("1930", "credit")])
    assert [row["account"] for row in out] == ["2012", "1930"]
    assert len(reads) == 1

  @LIBRARY_HEAD
  async def test_hands_back_lines_without_the_skattekonto_as_they_are_without_a_read(self, session: AsyncSession, firm: UUID) -> None:
    lines = [line("6110", "debit"), line("1930", "credit")]
    with account_reads((await session.connection()).sync_connection) as reads:
      assert await library_lines_for_company_skattekonto(session, firm, lines) is lines
    assert reads == []
