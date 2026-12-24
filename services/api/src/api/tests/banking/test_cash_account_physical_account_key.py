"""Port of src/lib/cash-accounts/__tests__/physical-account-key.test.ts (12 cases): physicalAccountKey, sameCashAccount
(api.cash_accounts.ledger_slots), readPhysicalKeys and supersededTwins (api.cash_accounts.twins). The queued reads are real
rows; "reads nothing" counts the statements the session sends."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.cash_accounts.service import physical_account_key, same_cash_account
from api.cash_accounts.twins import read_physical_keys, superseded_twins
from api.models.user import User
from api.tests.banking.cash_world import IBAN, World, hidden, statements
from sqlalchemy.ext.asyncio import AsyncSession


@pytest_asyncio.fixture
async def w(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user.id)


class TestPhysicalAccountKey:
  KEY = physical_account_key({"iban": IBAN, "currency": "SEK"})

  def test_reads_one_account_however_a_bank_spells_it(self) -> None:
    assert physical_account_key({"iban": "SE45 5000 0000 0583 9825 7466", "currency": "SEK"}) == self.KEY
    assert physical_account_key({"iban": "se4550000000058398257466", "currency": "sek"}) == self.KEY

  def test_a_bank_that_names_no_currency_means_sek_the_column_default(self) -> None:
    assert physical_account_key({"iban": IBAN, "currency": None}) == self.KEY
    assert physical_account_key({"iban": IBAN, "currency": ""}) == self.KEY
    assert physical_account_key({"iban": IBAN}) == self.KEY

  def test_another_currency_on_one_iban_is_another_account(self) -> None:
    assert physical_account_key({"iban": IBAN, "currency": "EUR"}) != self.KEY

  def test_a_row_without_an_iban_has_no_key(self) -> None:
    assert physical_account_key({"iban": None, "currency": "SEK"}) is None
    assert physical_account_key({"iban": "   ", "currency": "SEK"}) is None


class TestSameCashAccount:
  KEYS = {"a": "K", "b": "K", "c": "L"}

  def test_a_null_side_stays_compatible_and_a_row_is_itself(self) -> None:
    assert same_cash_account(None, "a", self.KEYS) is True
    assert same_cash_account("a", None, self.KEYS) is True
    assert same_cash_account("x", "x", self.KEYS) is True

  def test_two_rows_are_one_account_only_on_one_key(self) -> None:
    assert same_cash_account("a", "b", self.KEYS) is True
    assert same_cash_account("a", "c", self.KEYS) is False

  def test_a_row_without_a_key_matches_only_itself(self) -> None:
    assert same_cash_account("a", "x", self.KEYS) is False
    assert same_cash_account("x", "y", self.KEYS) is False


@pytest.mark.asyncio
class TestReadPhysicalKeys:
  async def test_reads_nothing_while_the_ids_name_one_account(self, w: World) -> None:
    async with statements(w.session) as seen:
      assert await read_physical_keys(w.session, w.company_id, [w.id("a"), w.id("a"), None]) == {}
    assert seen == []

  async def test_keys_the_rows_with_an_iban(self, w: World) -> None:
    await w.rows({"id": "a", "ledger_account": "1930", "iban": IBAN}, {"id": "b", "ledger_account": "1940", "iban": None})
    assert await read_physical_keys(w.session, w.company_id, [w.id("a"), w.id("b")]) == {w.id("a"): f"{IBAN}|SEK"}
    # Another company's ids answer nothing.
    assert await read_physical_keys(w.session, uuid4(), [w.id("a"), w.id("b")]) == {}

  async def test_a_failed_read_answers_no_keys_two_rows_read_as_two_accounts(self, w: World) -> None:
    async with hidden(w.session, "cash_accounts"):
      assert await read_physical_keys(w.session, w.company_id, [w.id("a"), w.id("b")]) == {}


def twin(id_: str, ledger: str, **over: Any) -> dict[str, Any]:
  return {
    "id": id_,
    "ledger_account": ledger,
    "is_primary": False,
    "created_at": f"2026-01-0{1 if id_ == 'a' else 2}",
    "iban": IBAN,
    "currency": "SEK",
    **over,
  }


@pytest.mark.asyncio
class TestSupersededTwins:
  async def test_reads_nothing_without_twins(self, w: World) -> None:
    async with statements(w.session) as seen:
      assert await superseded_twins(w.session, w.company_id, [twin("a", "1930"), twin("b", "1940", iban="SE7280000810340009783242")]) == {}
    assert seen == []

  async def test_a_row_without_an_iban_is_no_twin(self, w: World) -> None:
    assert await superseded_twins(w.session, w.company_id, [twin("a", "1930", iban=None), twin("b", "1940", iban=None)]) == {}

  async def test_folds_onto_the_keeper_and_folds_nothing_without_one(self, w: World) -> None:
    # No TS case: the folded answer, the split account and the failed read.
    rows = [twin("a", "1930"), twin("b", "1940")]
    assert await superseded_twins(w.session, w.company_id, rows) == {"b": "a"}
    async with hidden(w.session, "journal_entry_lines"):
      assert await superseded_twins(w.session, w.company_id, rows) == {}
