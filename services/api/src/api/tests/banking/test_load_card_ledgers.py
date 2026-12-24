"""Port of src/lib/cash-accounts/__tests__/load-card-ledgers.test.ts (3), and find_card_cash_account, which the TS did not
test. The company's card rows are real cash_accounts rows."""

import pytest
from api.cash_accounts.load_card_ledgers import find_card_cash_account, load_card_ledgers, needs_card_ledgers
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


def test_asks_only_when_the_bank_leg_is_card_shaped_and_not_the_row_s_own_ledger() -> None:
  assert needs_card_ledgers({"debit_account": "6540", "credit_account": "2890"}, -349, "1930") is True
  assert needs_card_ledgers({"debit_account": "2890", "credit_account": "6540"}, 349, "1930") is True
  assert needs_card_ledgers({"debit_account": "6540", "credit_account": "2890"}, -349, "2890") is False
  assert needs_card_ledgers({"debit_account": "6540", "credit_account": "1930"}, -349, "1930") is False
  # The counter leg is never the bank leg.
  assert needs_card_ledgers({"debit_account": "2890", "credit_account": "1930"}, -12345, "1930") is False


@pytest.mark.asyncio
async def test_reads_the_company_s_card_rows(session: AsyncSession) -> None:
  s, other = await seed_company(session), await seed_company(session)
  for company, ledger, kind in ((s, "2890", "card"), (s, "2899", "card"), (s, "1930", "bank"), (other, "2480", "card")):
    await session.execute(
      text(
        """
          INSERT INTO cash_accounts (company_id, name, currency, ledger_account, kind, source, is_primary)
          VALUES (:c, 'Konto', 'SEK', :l, :k, 'manual', false) ON CONFLICT DO NOTHING
        """
      ),
      {"c": company.company_id, "l": ledger, "k": kind},
    )
  assert sorted(await load_card_ledgers(session, s.company_id)) == ["2890", "2899"]


@pytest.mark.asyncio
async def test_answers_nothing_when_the_read_fails(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  async def boom(*_args: object, **_kwargs: object) -> None:
    raise DBAPIError("SELECT", {}, Exception("boom"))

  monkeypatch.setattr(session, "execute", boom)
  assert await load_card_ledgers(session, "00000000-0000-0000-0000-000000000001") == []


@pytest.mark.asyncio
async def test_finds_the_company_s_card_by_its_ledger(session: AsyncSession) -> None:
  s, other = await seed_company(session), await seed_company(session)
  for company, ledger, kind in ((s, "2890", "card"), (s, "1935", "bank"), (other, "2899", "card")):
    await session.execute(
      text(
        "INSERT INTO cash_accounts (company_id, name, currency, ledger_account, kind, source, is_primary) VALUES (:c, 'Kort', 'SEK', :l, :k, 'manual', false)"
      ),
      {"c": company.company_id, "l": ledger, "k": kind},
    )
  card = await find_card_cash_account(session, s.company_id, "2890")
  assert card is not None
  assert (card["currency"], card["enabled"], card["name"]) == ("SEK", True, "Kort")
  assert isinstance(card["id"], str)
  # Another company's card, no card there, and a ledger no card can have.
  for ledger in ("2899", "2898", "1935"):
    assert await find_card_cash_account(session, s.company_id, ledger) is None


@pytest.mark.asyncio
async def test_a_failed_card_read_raises(session: AsyncSession) -> None:
  with pytest.raises(RuntimeError, match="card cash account lookup failed: "):
    await find_card_cash_account(session, "not-a-uuid", "2890")
