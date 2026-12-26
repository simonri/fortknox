"""The guided transition to K3, BFNAR 2012:1 kap. 35 (src/lib/bokslut/k3-transition/__tests__/transition-service.test.ts): the
voucher before it is posted (35.11), with the opening deferred tax on the buildings' differences the day before the transition and
the stated adjustments, all against the form's balanserat resultat, never through the income statement. Over a real register,
ledger and framework rows. The RPC and the table's guard are tests/integrity/test_pg_k3_transition.py's; starting, changing,
dropping and committing the transition, which Accounted tested through its pg suite, are covered here at the service. The trial balance is
planted until the reports module's lands."""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.engine import reverse_entry
from api.bookkeeping.rows import pg_value
from api.bookkeeping.service import K3TransitionBlockedError, K3TransitionInvalidError
from api.closing import k3_transition as service
from api.closing.asset_transition_split import split_asset_at_transition
from api.reports import service as reports
from api.tests.bookkeeping.engine_api05 import insert_accounts
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.closing.test_pg_asset_transition_split import SPLIT, UNDO
from api.tests.fixtures.pg import scalar, seed_company
from api.tests.integrity.test_pg_k3_transition import Company, company, depreciated_building, insert_asset, run
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

EMPTY: dict[str, Any] = {"adjustments": [], "loss_carryforward": None, "manual_items": []}
RENT = {**EMPTY, "adjustments": [{"account_number": "1790", "amount": Decimal(12_500), "description": "Förutbetald hyra"}]}


class Books:
  """An aktiebolag with 2025 under K2 and 2026 as its first K3 year."""

  def __init__(self, session: AsyncSession, seed: Company) -> None:
    self.session, self.seed, self.company_id = session, seed, seed.company_id
    self.year = str(seed.fiscal_period_id)
    self.trial_balance: list[dict[str, Any]] = []

  def opening_balance(self, account: str, *, debit: int = 0, credit: int = 0) -> None:
    held = {"debit": Decimal(debit), "credit": Decimal(credit)}
    # The year's own bookings are not what the ledger held at the transition.
    closing = {"closing_debit": Decimal(999), "closing_credit": Decimal(0)}
    self.trial_balance.append({"account_number": account, "opening_debit": held["debit"], "opening_credit": held["credit"], **closing})

  async def start(self) -> dict[str, Any]:
    return await service.start_k3_transition(self.session, self.company_id, self.seed.user_id, {"fiscal_period_id": self.year})

  async def update(self, **change: Any) -> dict[str, Any]:
    return await service.update_k3_transition(self.session, self.company_id, change)

  async def preview(self, input_: dict[str, Any] = EMPTY) -> dict[str, Any]:
    return await service.preview_k3_transition(self.session, self.company_id, input_)

  async def commit(self, input_: dict[str, Any] = EMPTY) -> dict[str, Any]:
    return await service.commit_k3_transition_posting(self.session, self.company_id, self.seed.user_id, input_)

  async def buildings(self) -> UUID:
    """A building carried at 880 000 with a tax value of 780 000 at the transition, and one without a tax plan."""
    planned = await depreciated_building(self.session, self.seed)
    await self.session.flush()
    await run(self.session, "UPDATE assets SET tax_depreciation_rate = 2.2, tax_depreciation_from = '2016-01-01' WHERE id = :a", a=planned)
    unplanned = await insert_asset(self.session, self.seed)
    await run(self.session, "UPDATE assets SET name = 'Lager' WHERE id = :a", a=unplanned)
    return planned

  async def framework(self, framework: str) -> None:
    await run(self.session, "UPDATE fiscal_period_frameworks SET framework = :f WHERE fiscal_period_id = :p", f=framework, p=self.seed.fiscal_period_id)


async def refusal(answer: Any) -> str:
  with pytest.raises(K3TransitionBlockedError) as refused:
    await answer
  return str(refused.value.reason)


@pytest_asyncio.fixture
async def books(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Books:
  fake_engine_owner_stubs(monkeypatch)
  seed = await company(session)
  await insert_accounts(session, seed.company_id, seed.user_id, "1370", "1790", "2091", "2240")
  books = Books(session, seed)

  async def trial_balance(_: AsyncSession, company_id: UUID, fiscal_period_id: str, *, closing_entry: str) -> dict[str, Any]:
    assert (company_id, fiscal_period_id, closing_entry) == (books.company_id, books.year, "include")
    return {"rows": books.trial_balance}

  monkeypatch.setattr(reports, "generate_trial_balance", trial_balance)
  return books


def booked(lines: list[dict[str, Any]]) -> list[tuple[str, Decimal, Decimal]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines]


class TestPreview:
  async def test_books_the_opening_deferred_tax_and_the_adjustments_against_2091_on_the_transition_date(self, books: Books) -> None:
    await books.buildings()
    await books.start()
    preview = await books.preview(RENT)
    assert (preview["transition_date"], preview["equity_account"]) == ("2026-01-01", "2091")
    tax = preview["deferred_tax"]
    assert (tax["relief"], tax["rate"], tax["opening"], tax["change"], tax["held"]) == (False, Decimal("0.206"), 20_600, 20_600, 0)
    [item] = tax["items"]
    # At the transition date: the carrying amount and the tax value the day before the first K3 year.
    assert (item["kind"], item["carrying_amount"], item["tax_value"]) == ("building", 880_000, 780_000)
    assert booked(preview["lines"]) == [("2091", 20_600, 0), ("2240", 0, 20_600), ("1790", 12_500, 0), ("2091", 0, 12_500)]
    [no_plan, unsplit] = preview["warnings"]
    assert no_plan.startswith("Lager har ingen skattemässig avskrivningsplan")
    assert unsplit.startswith("2 materiella anläggningstillgångar har en plan för hela tillgången.")

  async def test_books_only_the_change_from_what_the_ledger_holds_and_the_loss_and_the_manual_differences(self, books: Books) -> None:
    books.opening_balance("2240", credit=5_000)
    await books.start()
    given = EMPTY | {
      "loss_carryforward": {"deficit": Decimal(100_000), "reason": "Ny storkund"},
      "manual_items": [{"label": "Garanti", "nature": "liability", "carrying_amount": Decimal(40_000), "tax_value": Decimal(0)}],
    }
    preview = await books.preview(given)
    tax = preview["deferred_tax"]
    assert [(item["kind"], item["deferred_tax"]) for item in tax["items"]] == [("loss_carryforward", -20_600), ("manual", -8_240)]
    assert tax["items"][0]["reason"] == "Ny storkund"
    assert (tax["held"], tax["opening"], tax["change"]) == (5_000, -28_840, -33_840)
    assert booked(preview["lines"]) == [("2091", 0, 33_840), ("2240", 5_000, 0), ("1370", 28_840, 0)]

  async def test_books_no_deferred_tax_under_the_35_27_relief(self, books: Books) -> None:
    await books.buildings()
    await books.start()
    await books.update(deferred_tax_relief=True)
    preview = await books.preview()
    tax = preview["deferred_tax"]
    assert (tax["relief"], tax["opening"], tax["change"], tax["items"]) == (True, 0, 0, [])
    assert preview["lines"] == []
    assert not any("Lager" in warning for warning in preview["warnings"])

  async def test_refuses_a_committed_transition_and_an_adjustment_off_the_balance_sheet(self, books: Books) -> None:
    await books.start()
    with pytest.raises(K3TransitionInvalidError, match="Konto 5010: en övergångsjustering"):
      await books.preview(EMPTY | {"adjustments": [{"account_number": "5010", "amount": Decimal(100), "description": "Hyra"}]})
    await books.commit()
    assert await refusal(books.preview()) == "committed"

  async def test_refuses_before_the_transition_is_started(self, books: Books) -> None:
    assert await refusal(books.preview()) == "not_started"

  async def test_refuses_when_the_transition_year_is_no_longer_reported_under_k3(self, books: Books) -> None:
    await books.start()
    await books.framework("k2")
    assert await refusal(books.preview()) == "not_k3"

  async def test_refuses_a_locked_year(self, books: Books) -> None:
    await books.start()
    await run(books.session, "UPDATE fiscal_periods SET locked_at = now() WHERE id = :p", p=books.seed.fiscal_period_id)
    assert await refusal(books.preview()) == "period_locked"


class TestYear:
  async def test_a_year_with_no_framework_record_reads_the_company_default_not_a_confirmed_choice(self, books: Books) -> None:
    await run(books.session, "DELETE FROM fiscal_period_frameworks WHERE fiscal_period_id = :p", p=books.seed.fiscal_period_id)
    await run(books.session, "UPDATE companies SET accounting_framework = 'k2' WHERE id = :c", c=books.company_id)
    assert await service.k3_transition_year(books.session, books.company_id, books.year) == {
      "fiscal_period_id": books.year,
      "framework": "k2",
      "framework_source": "company_fallback",
      "framework_confirmed": False,
      "open": True,
    }

  async def test_a_year_elected_k3_is_a_confirmed_choice(self, books: Books) -> None:
    await run(
      books.session, "UPDATE fiscal_period_frameworks SET source = 'election', decided_at = now() WHERE fiscal_period_id = :p", p=books.seed.fiscal_period_id
    )
    year = await service.k3_transition_year(books.session, books.company_id, books.year)
    assert year is not None
    assert (year["framework"], year["framework_source"], year["framework_confirmed"]) == ("k3", "election", True)
    assert await service.k3_transition_year(books.session, books.company_id, str(uuid4())) is None


class TestStart:
  async def test_starts_once_and_answers_the_state(self, books: Books) -> None:
    empty = {"transition": None, "committed": False, "period": None, "assets": []}
    assert await service.get_k3_transition(books.session, books.company_id) == empty
    building = str(await books.buildings())
    state = await books.start()
    assert state["committed"] is False
    assert (
      state["transition"].items()
      >= {
        "fiscal_period_id": books.year,
        "deferred_tax_relief": False,
        "relief_rules": [],
        "changed_principles": "",
        "journal_entry_id": None,
        "opening_deferred_tax": 0,
        "deferred_tax_items": [],
        "committed_at": None,
      }.items()
    )
    assert (state["period"]["id"], state["period"]["period_start"], state["period"]["is_closed"]) == (books.year, "2026-01-01", False)
    assert building in [asset["asset_id"] for asset in state["assets"]]
    # The dry run says so itself, before the table's key would.
    again = {"fiscal_period_id": books.year}
    assert await refusal(service.check_start_k3_transition(books.session, books.company_id, again)) == "already_started"
    assert await refusal(books.start()) == "already_started"

  async def test_refuses_a_year_outside_the_company_a_k2_year_and_a_locked_one(self, books: Books) -> None:
    other = await seed_company(books.session)
    with pytest.raises(Exception, match="Fiscal period not found") as missing:
      await service.check_start_k3_transition(books.session, books.company_id, {"fiscal_period_id": str(other.fiscal_period_id)})
    assert missing.value.code == "PERIOD_NOT_FOUND"  # type: ignore[attr-defined]
    k2_year = {"fiscal_period_id": str(books.seed.previous_period_id)}
    assert await refusal(service.check_start_k3_transition(books.session, books.company_id, k2_year)) == "not_k3"
    await run(books.session, "UPDATE fiscal_periods SET locked_at = now() WHERE id = :p", p=books.seed.fiscal_period_id)
    assert await refusal(books.start()) == "period_locked"


class TestUpdateAndDelete:
  async def test_saves_the_relief_and_the_note_facts_and_leaves_the_rest(self, books: Books) -> None:
    assert await refusal(books.update(deferred_tax_relief=True)) == "not_started"
    await books.start()
    saved = (await books.update(relief_rules=["35.24", "35.22", "35.24"], changed_principles="  Komponentavskrivning "))["transition"]
    assert (saved["deferred_tax_relief"], saved["relief_rules"], saved["changed_principles"]) == (False, ["35.22", "35.24"], "Komponentavskrivning")
    saved = (await books.update(deferred_tax_relief=True))["transition"]
    assert (saved["deferred_tax_relief"], saved["relief_rules"], saved["changed_principles"]) == (True, ["35.22", "35.24"], "Komponentavskrivning")

  async def test_keeps_the_relief_of_a_committed_transition_and_lets_its_note_facts_change(self, books: Books) -> None:
    await books.start()
    await books.commit()
    assert await refusal(service.check_update_k3_transition(books.session, books.company_id, {"deferred_tax_relief": True})) == "committed"
    assert await refusal(books.update(deferred_tax_relief=True)) == "committed"
    assert await refusal(service.delete_k3_transition(books.session, books.company_id)) == "committed"
    state = await books.update(deferred_tax_relief=False, changed_principles="Leasing")
    assert (state["committed"], state["transition"]["changed_principles"]) == (True, "Leasing")

  async def test_is_dropped_once_no_splits_are_left(self, books: Books) -> None:
    assert await refusal(service.delete_k3_transition(books.session, books.company_id)) == "not_started"
    building = str(await books.buildings())
    await books.start()
    await split_asset_at_transition(books.session, books.company_id, building, SPLIT)
    assert await refusal(service.check_delete_k3_transition(books.session, books.company_id)) == "has_splits"
    assert await refusal(service.delete_k3_transition(books.session, books.company_id)) == "has_splits"
    await split_asset_at_transition(books.session, books.company_id, building, UNDO)
    await service.delete_k3_transition(books.session, books.company_id)
    assert (await service.get_k3_transition(books.session, books.company_id))["transition"] is None


class TestCommit:
  async def test_posts_the_voucher_and_marks_the_transition_committed_and_a_storno_opens_it_again(self, books: Books) -> None:
    await books.buildings()
    await books.start()
    result = await books.commit(RENT)
    entry = result["entry"]
    assert (entry["status"], entry["source_type"], pg_value(entry["entry_date"])) == ("posted", "system", "2026-01-01")
    assert entry["description"] == "Övergång till K3 (BFNAR 2012:1 kap. 35)"
    assert len(entry["lines"]) == len(result["preview"]["lines"]) == 4
    state = await service.get_k3_transition(books.session, books.company_id)
    assert state["committed"] is True
    assert (state["transition"]["journal_entry_id"], state["transition"]["opening_deferred_tax"]) == (str(entry["id"]), 20_600)
    assert [item["label"] for item in state["transition"]["deferred_tax_items"]] == ["Kontorshus"]
    assert await refusal(books.commit(RENT)) == "committed"

    await reverse_entry(books.session, books.company_id, books.seed.user_id, entry["id"])
    assert (await service.get_k3_transition(books.session, books.company_id))["committed"] is False
    assert (await books.preview(RENT))["lines"] == result["preview"]["lines"]

  async def test_marks_the_transition_committed_without_a_voucher_when_there_is_nothing_to_book(self, books: Books) -> None:
    await books.start()
    result = await books.commit()
    assert (result["entry"], result["preview"]["lines"]) == (None, [])
    assert (await service.get_k3_transition(books.session, books.company_id))["committed"] is True
    assert await scalar(books.session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=books.company_id) == 0

  async def test_answers_a_lock_date_on_a_transition_without_a_voucher_as_period_locked(self, books: Books) -> None:
    await books.start()
    await run(
      books.session,
      "INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, '2026-01-31')",
      c=books.company_id,
      u=books.seed.user_id,
    )
    assert await refusal(books.commit()) == "period_locked"

  async def test_names_the_first_k3_year_in_the_business_event(self) -> None:
    event = service.k3_transition_business_event(fiscal_period_id="period-1", transition_date="2026-01-01", amount=Decimal(100))
    assert (event["kind"], event["occurredOn"], event["amountSek"]) == ("ledger.k3_transition", "2026-01-01", 100)
    assert event["subject"] == {"type": "fiscal_period", "id": "period-1"}
