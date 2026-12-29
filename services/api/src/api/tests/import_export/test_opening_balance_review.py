"""Confirming the opening balance review an SIE import raised on the next year (crm#1967; port of
src/lib/import/opening-balance/__tests__/review.test.ts): one service for the review dialog's route and the staged MCP operation. The
confirmation mirrors the dialog: it is allowed whatever the IB/UB comparison shows, and the dry run reports that comparison."""

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.js_error import error_with
from api.common.logger import create_logger
from api.models.user import User
from api.sie import service as sie
from api.sie.opening_balance import review
from api.tests.fixtures.accounted_opening_sql import use_accounted_opening_sql
from api.tests.import_export.arcim import Fake, Fakes
from api.tests.reports.conftest import Books
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TOKEN = "22222222-2222-4222-8222-222222222222"
OTHER = "55555555-5555-4555-8555-555555555555"
NAME = "Räkenskapsår 2026"

type Acknowledge = Callable[..., Awaitable[OperationOutcome]]


@pytest_asyncio.fixture
async def books(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Books:
  """2025 closed on 105 on 1930 and 2081, and 2026 opened on it with an open review, raised by an import of 2025."""
  use_accounted_opening_sql(monkeypatch)
  books = Books(session, company, user.id, uuid4())
  await books.accounts(**{"1930": "Företagskonto", "2081": "Aktiekapital"})
  before = await books.insert("fiscal_periods", name="Räkenskapsår 2025", period_start="2025-01-01", period_end="2025-12-31")
  await books.insert("fiscal_periods", id=str(books.period_id), name=NAME, period_start="2026-01-01", period_end="2026-12-31", previous_period_id=before)
  await books.verifikat("2025-06-01", ("1930", 105, 0), ("2081", 0, 105), fiscal_period_id=before)
  await opens_on(books, 105)
  return books


async def opens_on(books: Books, amount: int) -> None:
  entry_id = await books.verifikat("2026-01-01", ("1930", amount, 0), ("2081", 0, amount), source_type="opening_balance")
  import_id = await books.insert(
    "sie_imports", filename="2025.SE", file_hash=uuid4().hex, sie_type=4, status="completed", job_kind="import", job_state="completed", job_phase="finalize"
  )
  await set_year(
    books,
    opening_balance_entry_id=UUID(entry_id),
    opening_balance_review_entry_id=UUID(entry_id),
    opening_balance_review_token=UUID(TOKEN),
    opening_balance_review_reason="import",
    opening_balance_review_import_id=UUID(import_id),
  )


async def set_year(books: Books, **columns: Any) -> None:
  sets = ", ".join(f"{name} = :{name}" for name in columns)
  await books.session.execute(text(f"UPDATE fiscal_periods SET {sets} WHERE id = :p"), {**columns, "p": books.period_id})


async def year(books: Books) -> dict[str, Any]:
  found = await books.session.execute(text("SELECT * FROM fiscal_periods WHERE id = :p"), {"p": books.period_id})
  return dict(found.mappings().one())


@pytest.fixture
def acknowledge(books: Books) -> Acknowledge:
  async def call(*, dry_run: bool, period_id: Any = None, **seen: Any) -> OperationOutcome:
    ctx = OperationContext(session=books.session, company_id=books.company_id, user_id=books.user_id, log=create_logger("test"))
    outcome: OperationOutcome = await sie.acknowledge_opening_balance_review(
      ctx, {"fiscal_period_id": str(period_id or books.period_id), **seen}, dry_run=dry_run
    )
    return outcome

  return call


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
  return Fakes(monkeypatch)


@pytest.fixture
def rpc(fakes: Fakes) -> Fake:
  fake: Fake = fakes.patch(sie, "acknowledge_sie_opening_balance_review", None)
  return fake


class TestRefusals:
  async def test_answers_not_found_for_a_year_outside_the_company(self, books: Books, acknowledge: Acknowledge, rpc: Fake) -> None:
    elsewhere = await books.insert("fiscal_periods", company_id=uuid4(), name="2026", period_start="2026-01-01", period_end="2026-12-31")
    outcome = await acknowledge(dry_run=True, period_id=elsewhere)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "OB_PERIOD_NOT_FOUND", {"fiscal_period_id": elsewhere})
    assert rpc.calls == []

  async def test_answers_not_pending_for_a_year_whose_review_is_confirmed_or_was_never_raised(self, books: Books, acknowledge: Acknowledge, rpc: Fake) -> None:
    await set_year(
      books,
      opening_balance_review_token=None,
      opening_balance_review_reason=None,
      opening_balance_review_import_id=None,
      opening_balance_review_entry_id=None,
    )
    outcome = await acknowledge(dry_run=False, review_token=TOKEN)
    assert (outcome.code, outcome.details["period_name"]) == ("OB_REVIEW_NOT_PENDING", NAME)
    assert rpc.calls == []

  async def test_answers_changed_for_a_token_a_later_import_replaced(self, books: Books, acknowledge: Acknowledge, rpc: Fake) -> None:
    await set_year(books, opening_balance_review_token=UUID(OTHER))
    assert (await acknowledge(dry_run=False, review_token=TOKEN)).code == "OB_REVIEW_CHANGED"
    assert rpc.calls == []

  @pytest.mark.parametrize("seen", [OTHER, None])
  async def test_answers_changed_for_an_ib_verifikat_corrected_since_the_review_was_read(self, acknowledge: Acknowledge, rpc: Fake, seen: str | None) -> None:
    """None: the caller saw a year without an IB, which has one now."""
    assert (await acknowledge(dry_run=False, review_token=TOKEN, opening_balance_entry_id=seen)).code == "OB_REVIEW_CHANGED"
    assert rpc.calls == []

  async def test_refuses_a_member_on_the_dry_run_before_comparing_anything(self, books: Books, acknowledge: Acknowledge, fakes: Fakes) -> None:
    compared: Fake = fakes.patch(review, "validate_balance_continuity", None)
    await books.role("member")
    outcome = await acknowledge(dry_run=True)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "FORBIDDEN", {"required_roles": ["owner", "admin"]})
    assert outcome.message_sv == "Endast ägare och administratörer kan bekräfta granskningen."
    assert outcome.message_en == "Only owners and administrators can confirm the review."
    assert compared.calls == []

  @pytest.mark.parametrize("refusal", ["member", "gone", "running", "changed"])
  async def test_maps_the_rpcs_refusals(self, books: Books, acknowledge: Acknowledge, monkeypatch: pytest.MonkeyPatch, refusal: str) -> None:
    """The real RPC refusing: what the year became between the read and the write. Its SQLSTATEs and messages are the SQL's."""
    real = sie.acknowledge_sie_opening_balance_review

    async def racing(session: AsyncSession, company_id: UUID, period_id: UUID, *rest: Any) -> None:
      match refusal:
        case "member":
          await books.role("member")
        case "gone":
          period_id = uuid4()
        case "running":
          await books.insert(
            "sie_imports", filename="x.SE", file_hash=uuid4().hex, sie_type=4, status="pending", job_kind="import", job_state="running", job_phase="vouchers"
          )
        case "changed":
          await set_year(books, opening_balance_review_token=UUID(OTHER))
      await real(session, company_id, period_id, *rest)

    monkeypatch.setattr(sie, "acknowledge_sie_opening_balance_review", racing)
    outcome = await acknowledge(dry_run=False)
    codes = {"member": "FORBIDDEN", "gone": "OB_PERIOD_NOT_FOUND", "running": "OB_REVIEW_IMPORT_RUNNING", "changed": "OB_REVIEW_CHANGED"}
    assert (outcome.ok, outcome.code) == (False, codes[refusal])
    if refusal == "member":
      assert outcome.message_en == "Only owners and administrators can confirm the review."
    assert (await year(books))["opening_balance_review_token"] is not None

  async def test_raises_a_database_failure_that_is_not_a_refusal_for_the_door_to_classify(self, acknowledge: Acknowledge, rpc: Fake) -> None:
    rpc.answer = error_with("statement timeout", sqlstate="57014")
    with pytest.raises(Exception, match="statement timeout"):
      await acknowledge(dry_run=False)


class TestDryRun:
  async def test_previews_the_open_review_with_ib_equal_to_the_previous_years_ub_and_writes_nothing(
    self, books: Books, acknowledge: Acknowledge, rpc: Fake
  ) -> None:
    before = await year(books)
    outcome = await acknowledge(dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview == {
      "fiscal_period_id": str(books.period_id),
      "period_name": NAME,
      "review_token": TOKEN,
      "opening_balance_entry_id": str(before["opening_balance_entry_id"]),
      "review_reason": "import",
      "sie_import_id": str(before["opening_balance_review_import_id"]),
      "previous_period_name": "Räkenskapsår 2025",
      "ib_matches_previous_ub": True,
      "checked_accounts": 2,
      "discrepancies": [],
    }
    assert rpc.calls == []
    assert await year(books) == before

  async def test_lists_every_account_where_the_ib_differs_and_does_not_refuse(self, books: Books, acknowledge: Acknowledge) -> None:
    """The dialog confirms with differences too."""
    await opens_on(books, 100)
    outcome = await acknowledge(dry_run=True, review_token=TOKEN)
    assert (outcome.ok, outcome.preview["ib_matches_previous_ub"]) == (True, False)
    assert outcome.preview["discrepancies"] == [
      {"account_number": "1930", "account_name": "Företagskonto", "previous_ub_net": 105, "current_ib_net": 100, "difference": 5},
      {"account_number": "2081", "account_name": "Aktiekapital", "previous_ub_net": -105, "current_ib_net": -100, "difference": -5},
    ]


class TestCommit:
  async def test_confirms_the_review_it_read_in_the_acting_persons_name(self, books: Books, acknowledge: Acknowledge, fakes: Fakes) -> None:
    # The commit does not compare: the RPC is the record, the preview showed the comparison.
    compared: Fake = fakes.patch(review, "validate_balance_continuity", None)
    before = await year(books)
    entry_id, import_id = str(before["opening_balance_entry_id"]), str(before["opening_balance_review_import_id"])
    outcome = await acknowledge(dry_run=False, review_token=TOKEN, opening_balance_entry_id=entry_id)
    assert (outcome.ok, outcome.data) == (True, {"fiscal_period_id": str(books.period_id), "period_name": NAME, "reviewed": True})
    assert compared.calls == []

    after = await year(books)
    cleared = [f"opening_balance_review_{name}" for name in ("token", "reason", "import_id", "entry_id")]
    assert [after[name] for name in cleared] == [None] * 4
    assert after["opening_balance_entry_id"] == before["opening_balance_entry_id"]
    logged = await books.session.execute(
      text("SELECT user_id, actor_id, actor_type, old_state, new_state FROM audit_log WHERE record_id = :p AND description LIKE 'Manual review%'"),
      {"p": books.period_id},
    )
    entry = logged.one()
    assert (entry.user_id, entry.actor_id, entry.actor_type) == (books.user_id, books.user_id, "user")
    assert entry.old_state == {"importId": import_id, "reviewToken": TOKEN, "observedEntryId": entry_id, "reason": "import"}
    assert (entry.new_state["reviewedEntryId"], bool(entry.new_state["reviewedAt"])) == (entry_id, True)

  async def test_confirms_a_year_without_an_ib_verifikat_against_none_as_the_dialog_does(self, books: Books, acknowledge: Acknowledge) -> None:
    await set_year(books, opening_balance_entry_id=None, opening_balance_review_entry_id=None, opening_balance_review_reason="undo")
    outcome = await acknowledge(dry_run=False, review_token=TOKEN, opening_balance_entry_id=None)
    assert outcome.ok
    assert (await year(books))["opening_balance_review_token"] is None
