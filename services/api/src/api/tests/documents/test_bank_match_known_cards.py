"""Port of src/lib/documents/bank-match/__tests__/known-cards.test.ts, against the migrated database: the company's
card accounts and bank rows are real rows, and the statements are watched to see which tables are read."""

from datetime import date
from typing import Any

import pytest
from api.documents import repository
from api.documents.bank_match.known_cards import read_known_cards
from api.tests.fixtures.pg import Seeded, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Reads:
  """The statements read_known_cards sends, as the TS's table mock recorded them."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.statements: list[tuple[str, dict[str, Any]]] = []
    real = repository.fetch

    async def spy(session: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> repository.Fetched:
      self.statements.append((sql, dict(params or {})))
      return await real(session, sql, params)

    monkeypatch.setattr(repository, "fetch", spy)

  def tables(self) -> list[str]:
    return ["transactions" if "FROM transactions" in sql else "cash_accounts" for sql, _ in self.statements]


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Reads:
  return Reads(monkeypatch)


async def card_account(session: AsyncSession, seeded: Seeded, cards: list[str]) -> None:
  await session.execute(
    text("""
      INSERT INTO cash_accounts (id, company_id, ledger_account, currency, is_primary, enabled, source, kind, card_last4)
      VALUES (gen_random_uuid(), :c, '2890', 'SEK', false, true, 'manual', 'card', :cards)
    """),
    {"c": seeded.company_id, "cards": cards},
  )


async def bank_row(session: AsyncSession, seeded: Seeded, description: str) -> None:
  await insert_transaction(session, seeded.company_id, seeded.user_id, description=description, transaction_date=date(2026, 10, 27))


class TestReadKnownCards:
  async def test_a_registered_company_card_is_known_without_a_bank_read(self, session: AsyncSession, seeded: Seeded, reads: Reads) -> None:
    await card_account(session, seeded, ["6776", "1111"])
    assert sorted(await read_known_cards(session, seeded.company_id, ["6776"])) == ["6776"]
    assert "transactions" not in reads.tables()
    sql, params = reads.statements[0]
    assert "company_id = CAST(CAST(:c AS text) AS uuid) AND kind = 'card'" in sql
    assert params == {"c": str(seeded.company_id)}

  async def test_a_card_the_companys_own_bank_rows_print_as_a_card_token_is_known(self, session: AsyncSession, seeded: Seeded, reads: Reads) -> None:
    await bank_row(session, seeded, "UBER TRIP K6776")
    assert sorted(await read_known_cards(session, seeded.company_id, ["6776"])) == ["6776"]
    assert [params["c"] for sql, params in reads.statements if "FROM transactions" in sql] == [str(seeded.company_id)]

  async def test_the_same_digits_as_an_amount_or_an_order_number_are_no_card_a_misread_number_is_unknown(
    self, session: AsyncSession, seeded: Seeded, reads: Reads
  ) -> None:
    await card_account(session, seeded, ["6776"])
    await bank_row(session, seeded, "ORDER 5905 BETALNING 2026-10-27")
    assert await read_known_cards(session, seeded.company_id, ["5905"]) == set()

  async def test_reads_nothing_for_no_card_number(self, session: AsyncSession, seeded: Seeded, reads: Reads) -> None:
    assert await read_known_cards(session, seeded.company_id, [None, "", "12345"]) == set()
    assert reads.tables() == []

  async def test_raises_on_a_failed_read_for_the_caller_to_treat_the_card_as_unknown(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def failing(_session: AsyncSession, _sql: str, _params: dict[str, Any] | None = None) -> repository.Fetched:
      return repository.Fetched(rows=[], error={"message": "boom"})

    monkeypatch.setattr(repository, "fetch", failing)
    with pytest.raises(RuntimeError, match="card account read failed"):
      await read_known_cards(session, seeded.company_id, ["6776"])
