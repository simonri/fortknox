"""Port of src/lib/skatteverket/__tests__/skattekonto-account.test.ts. The TS queued the answers of the SQL functions; here the books and
the choice are real. The TS mirror skattekontoAccountFor is the web's (apps/web/src/lib/skatteverket/skattekonto-account.test.ts)."""

from typing import Any

import pytest
from api.skatteverket import skattekonto_account
from api.skatteverket.service import resolve_skattekonto_account
from api.skatteverket.skattekonto_account import derive_skattekonto_account_from_books, ensure_skattekonto_account_derived, skattekonto_account_choices
from api.tax import skattekonto_account as sql_functions
from api.tests.fixtures.pg import scalar
from api.tests.skatteverket.skattekonto_books import SkattekontoBooks

pytestmark = pytest.mark.asyncio


async def runs_on(books: SkattekontoBooks, account: str) -> None:
  await books.verifikat((account, 100, 0), ("1930", 0, 100))


async def stored(books: SkattekontoBooks) -> str | None:
  return await scalar(books.session, "SELECT skattekonto_account FROM company_settings WHERE company_id = :c", c=books.seeded.company_id)


async def ensure(books: SkattekontoBooks) -> tuple[str | None, list[Exception]]:
  errors: list[Exception] = []
  return await ensure_skattekonto_account_derived(books.session, books.seeded.company_id, errors.append), errors


def answers(monkeypatch: pytest.MonkeyPatch, function: str, answer: Any) -> None:
  async def answered(*_: Any) -> Any:
    if isinstance(answer, Exception):
      raise answer
    return answer

  monkeypatch.setattr(sql_functions, function, answered)


class TestTheAccountsAFormMayRunItsSkattekontoOn:
  async def test_lets_an_enskild_firma_choose_2012_every_other_form_only_1630(self) -> None:
    assert skattekonto_account_choices("enskild_firma") == ["1630", "2012"]
    assert skattekonto_account_choices("aktiebolag") == ["1630"]
    assert skattekonto_account_choices("ekonomisk_forening") == ["1630"]
    assert skattekonto_account_choices("ideell_forening") == ["1630"]

  async def test_honours_a_stored_2012_only_for_an_enskild_firma(self, books: SkattekontoBooks) -> None:
    for form, choice, account in (("enskild_firma", "2012", "2012"), ("enskild_firma", None, "1630"), ("aktiebolag", "2012", "1630")):
      await books.become(form)
      await books.settings(skattekonto_account=choice)
      assert await resolve_skattekonto_account(books.session, books.seeded.company_id) == account


class TestResolveSkattekontoAccount:
  async def test_asks_the_one_resolver(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, "company_skattekonto_account", "2012")
    assert await resolve_skattekonto_account(books.session, books.seeded.company_id) == "2012"

  async def test_reads_1630_for_anything_but_a_known_account(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    for answer in (None, "1930"):
      answers(monkeypatch, "company_skattekonto_account", answer)
      assert await resolve_skattekonto_account(books.session, books.seeded.company_id) == "1630"

  async def test_raises_when_it_cannot_be_read(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, "company_skattekonto_account", TimeoutError("canceling statement due to statement timeout"))
    with pytest.raises(RuntimeError, match="skattekontots konto"):
      await resolve_skattekonto_account(books.session, books.seeded.company_id)


class TestDeriveSkattekontoAccountFromBooks:
  async def test_passes_the_books_evidence_through_none_without_any(self, books: SkattekontoBooks) -> None:
    assert await derive_skattekonto_account_from_books(books.session, books.seeded.company_id) is None
    await runs_on(books, "2012")
    assert await derive_skattekonto_account_from_books(books.session, books.seeded.company_id) == "2012"


class TestEnsureSkattekontoAccountDerived:
  async def test_stores_2012_once_for_an_unset_enskild_firma_whose_books_run_2012(self, books: SkattekontoBooks) -> None:
    await books.become("enskild_firma")
    await runs_on(books, "2012")
    assert await ensure(books) == ("2012", [])
    assert await stored(books) == "2012"

  async def test_leaves_a_choice_made_while_it_read_the_books(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    async def chosen_meanwhile(*_: Any) -> str:
      await books.settings(skattekonto_account="1630")
      return "2012"

    await books.become("enskild_firma")
    monkeypatch.setattr(skattekonto_account, "derive_skattekonto_account_from_books", chosen_meanwhile)
    assert await ensure(books) == ("1630", [])
    assert await stored(books) == "1630"

  async def test_stores_what_the_books_say_only_when_they_say_something(self, books: SkattekontoBooks) -> None:
    await books.become("enskild_firma")
    assert await ensure(books) == ("1630", [])
    assert await stored(books) is None

  @pytest.mark.parametrize(("form", "choice"), [("enskild_firma", "1630"), ("aktiebolag", None)])
  async def test_never_changes_a_stored_choice_and_never_derives_for_an_aktiebolag(
    self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch, form: str, choice: str | None
  ) -> None:
    async def not_asked(*_: Any) -> None:
      raise AssertionError("the books were asked")

    monkeypatch.setattr(skattekonto_account, "derive_skattekonto_account_from_books", not_asked)
    await books.become(form)
    await books.settings(skattekonto_account=choice)
    assert await ensure(books) == ("1630", [])
    assert await stored(books) == choice

  async def test_never_raises_a_failed_write_is_reported_and_the_company_resolves_as_it_is(
    self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await books.become("enskild_firma")

    async def not_an_account(*_: Any) -> str:
      return "9999"  # the column's CHECK refuses the write

    monkeypatch.setattr(skattekonto_account, "derive_skattekonto_account_from_books", not_an_account)
    account, errors = await ensure(books)
    assert (account, len(errors)) == ("1630", 1)

    answers(monkeypatch, "company_skattekonto_account", TimeoutError("timeout"))
    account, errors = await ensure(books)
    assert (account, len(errors)) == (None, 2)
