"""What the staged params of a register approval may hold, and what the approval does with them: ignored rows, company settings, dimension
values, recurring schedules, retagged lines, kundorder and draft invoices. Ports of src/lib/pending-operations/__tests__/
{ignore-transaction,company-settings,dimension-value,recurring-schedule,retag-line-dimensions,sales-order,update-invoice}-executor(s).test.ts,
on real rows; test_commit_registers, test_commit_transactions and test_commit_invoices hold the plain cases."""

from collections.abc import Callable
from datetime import UTC, date, datetime
from itertools import count
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.agent.pending.commit import invoices, registers
from api.companies import settings_service
from api.dimensions import retag_service
from api.events.bus import event_bus
from api.invoices import apply_recurring_schedule_update as schedule_update
from api.operations.types import OperationOutcome
from api.tests.agent.commit_world import KEY, Approved, CommitWorld
from api.tests.agent.conftest import Calls, scalars, set_role
from api.tests.fixtures.pg import insert_cash_account
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MISSING = "00000000-0000-4000-8000-000000000000"
amounts = count(100)


def refused(approved: Approved, status: int, code: str | None, says: str, *, kept: str = "rejected") -> bool:
  """Refused with this answer. A 404 or 409 is a proposal to stage again ('rejected' at once); any other refusal is a failure."""
  result = approved.result
  answered = "rejected" if status in (404, 409) else "failed"
  assert (result["http_status"], result.get("code"), result["status"], approved.row["status"]) == (status, code, answered, kept), result
  assert bool(result.get("auto_rejected")) == (answered == "rejected")
  assert says in result["error"], result["error"]
  return True


async def database_failure(session: AsyncSession, *_: Any, **__: Any) -> Any:
  async with session.begin_nested():
    await session.execute(text("SELECT 1 / 0"))


def failing_insert(real: Callable[..., Any], table: str, times: int = 1) -> Callable[..., Any]:
  """insert_rows whose first `times` writes to `table` the database refuses."""
  left = [times]

  async def insert(session: AsyncSession, into: str, rows: Any) -> Any:
    if into == table and left[0]:
      left[0] -= 1
      return await database_failure(session)
    return await real(session, into, rows)

  return insert


class TestIgnoreTransaction:
  @pytest_asyncio.fixture
  async def entry(self, world: CommitWorld) -> str:
    return await world.voucher(("5410", 100, 0), ("1930", 0, 100))

  async def skattekonto_row(self, world: CommitWorld, **columns: Any) -> str:
    values = {
      "company_id": world.company,
      "dedup_key": "skv-1",
      "transaktionsdatum": date(2026, 6, 15),
      "transaktionstext": "Intäktsränta",
      "belopp_skatteverket": 29,
      "status": "booked",
      **columns,
    }
    sql = f"INSERT INTO skattekonto_transactions ({', '.join(values)}) VALUES ({', '.join(f':{name}' for name in values)}) RETURNING id::text"
    return str((await scalars(world.session, sql, **values))[0])

  async def ignored(self, world: CommitWorld, *rows: str, table: str = "transactions") -> list[bool]:
    return [(await world.row(table, row))["is_ignored"] for row in rows]

  async def test_an_ignored_row_is_left_alone_and_can_be_restored(self, world: CommitWorld) -> None:
    row = await world.transaction()
    for ignored, changed in ((True, True), (True, False), (False, True)):
      data = await world.done("ignore_transaction", {"transaction_id": row, "ignored": ignored})
      assert data == {"transaction_id": row, "is_ignored": ignored, "changed": changed}
      assert await self.ignored(world, row) == [ignored]

  async def test_refuses_a_row_booked_through_its_links_only(self, world: CommitWorld) -> None:
    account = await insert_cash_account(world.session, world.company, "1930", is_primary=True)
    row = await world.transaction(-100, cash_account_id=account)
    parts = [await world.voucher(("5410", amount, 0), ("1930", 0, amount)) for amount in (60, 40)]
    await world.done("reconciliation_match", {"account_key": f"bank:{account}", "pairs": [{"external_ids": [row], "journal_entry_ids": parts}]})
    assert (await world.row("transactions", row))["journal_entry_id"] is None
    approved = await world.approve("ignore_transaction", {"transaction_id": row, "ignored": True})
    assert refused(approved, 409, "TX_IGNORE_ALREADY_BOOKED", "redan bokförd")
    assert await self.ignored(world, row) == [False]

  @pytest.mark.parametrize(
    ("params", "says"),
    [
      ({"transaction_id": "not-a-uuid"}, "transaction_id"),
      ({"transaction_id": MISSING, "skattekonto_transaction_id": MISSING}, "exactly one"),
      ({"transaction_ids": [MISSING]}, "transaction_ids needs the cash_account_id and before_date"),
      ({"transaction_id": MISSING, "transaction_ids": [MISSING], "cash_account_id": MISSING, "before_date": "2026-01-01"}, "exactly one"),
    ],
  )
  async def test_refuses_params_that_do_not_name_one_target(self, world: CommitWorld, params: dict[str, Any], says: str) -> None:
    assert refused(await world.approve("ignore_transaction", {"ignored": True, **params}), 400, None, says)

  async def test_a_skattekonto_row_is_ignored_and_restored(self, world: CommitWorld, entry: str) -> None:
    suggestion = {"suggested_journal_entry_id": entry, "suggested_at": datetime(2026, 6, 16, tzinfo=UTC)}
    row = await self.skattekonto_row(world, **suggestion)
    for ignored in (True, False):
      data = await world.done("ignore_transaction", {"skattekonto_transaction_id": row, "ignored": ignored})
      assert data == {"skattekonto_transaction_id": row, "is_ignored": ignored}
      assert await self.ignored(world, row, table="skattekonto_transactions") == [ignored]
    # Ignoring the row drops the match that was suggested for it.
    stored = await world.row("skattekonto_transactions", row)
    assert (stored["suggested_journal_entry_id"], stored["suggested_at"]) == (None, None)

  async def test_refuses_a_linked_skattekonto_row_and_one_the_company_lacks(self, world: CommitWorld, entry: str) -> None:
    row = await self.skattekonto_row(world, journal_entry_id=entry)
    linked = await world.approve("ignore_transaction", {"skattekonto_transaction_id": row, "ignored": True})
    assert refused(linked, 409, "TX_IGNORE_ALREADY_BOOKED", "Koppla bort")
    assert await self.ignored(world, row, table="skattekonto_transactions") == [False]
    assert refused(await world.approve("ignore_transaction", {"skattekonto_transaction_id": MISSING}), 404, "NOT_FOUND", "")

  async def test_restores_the_pinned_rows(self, world: CommitWorld) -> None:
    account = await insert_cash_account(world.session, world.company, "1930", is_primary=True)
    rows = [await world.transaction(-10 * n, date(2026, 2, n), cash_account_id=account) for n in (1, 2)]
    selection = {"cash_account_id": str(account), "before_date": "2026-03-01", "transaction_ids": rows}
    await world.done("ignore_transaction", {**selection, "ignored": True})
    assert await self.ignored(world, *rows) == [True, True]
    data = await world.done("ignore_transaction", {**selection, "ignored": False})
    assert data == {"is_ignored": False, "changed_count": 2, "skipped_count": 0}
    assert await self.ignored(world, *rows) == [False, False]


class TestCompanySettings:
  @pytest.fixture
  def payees(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    """The write-through to the cash accounts, its own unit."""
    payees = Calls(["SEK"])
    monkeypatch.setattr(settings_service.cash_accounts, "propagate_legacy_payee_write", payees)
    return payees

  async def stored(self, world: CommitWorld) -> dict[str, Any]:
    return (await scalars(world.session, "SELECT row_to_json(s) FROM company_settings s WHERE company_id = :c", c=world.company))[0]

  async def test_a_row_staged_in_the_old_shape(self, world: CommitWorld, payees: Calls) -> None:
    changes = {"bank_name": "Testbanken", "bankgiro": "5050-1055", "default_our_reference": "Test Contact"}
    data = await world.done("update_company_settings", {"changes": changes}, actor=KEY)
    assert (str(data["company_id"]), data["bankgiro"], data["contact_person"]) == (str(world.company), "5050-1055", "Test Contact")
    stored = await self.stored(world)
    assert {name: stored[name] for name in changes} == changes
    assert len(payees.seen) == 1

  async def test_contact_details_and_the_texts_of_an_invoice_email(self, world: CommitWorld, payees: Calls) -> None:
    texts = {"sv": {"subject": "Faktura {fakturanummer}", "body": "Tack for fortroendet."}, "en": {"greeting": "Hi {förnamn},"}}
    params = {"email": "faktura@example.se", "phone": "08-123 456 78", "website": "https://example.se", "invoice_email_texts": texts}
    data = await world.done("update_company_settings", params)
    assert (str(data["company_id"]), data["email"], data["invoice_email_texts"]) == (str(world.company), "faktura@example.se", texts)
    stored = await self.stored(world)
    assert {name: stored[name] for name in params} == params
    # No payment field: nothing is written through to the cash accounts.
    assert payees.seen == []

  async def test_a_members_approval_keeps_it_pending(self, world: CommitWorld) -> None:
    await set_role(world.session, world.tenant, "member")
    assert refused(await world.approve("update_company_settings", {"phone": "08-1"}), 403, "FORBIDDEN", "", kept="pending")
    assert (await self.stored(world))["phone"] is None

  @pytest.mark.parametrize(
    ("changes", "says"),
    [
      ({"invoice_email_texts": {"sv": {"body": "Betala med OCR {ocr}."}}}, "placeholder"),
      ({"company_id": "other-company", "bankgiro": "5050-1055"}, "nrecognized key"),
    ],
  )
  async def test_refuses_an_unknown_placeholder_and_a_tampered_field(self, world: CommitWorld, changes: dict[str, Any], says: str) -> None:
    approved = await world.approve("update_company_settings", {"changes": changes})
    assert (approved.result["status"], approved.result["http_status"], approved.row["status"]) == ("failed", 400, "rejected")
    assert says in approved.result["error"]
    assert (await self.stored(world))["bankgiro"] is None


class TestDimensionValue:
  async def test_keeps_the_dates_on_a_projekt_and_is_active(self, world: CommitWorld) -> None:
    params = {"sie_dim_no": 6, "code": "P011", "name": "Etapp 3", "start_date": "2026-01-01", "end_date": "2026-12-31"}
    data = await world.done("create_dimension_value", params)
    assert (data["sie_dim_no"], data["dimension_name"], data["code"], data["name"]) == (6, "Projekt", "P011", "Etapp 3")
    row = await world.row("dimension_values", data["dimension_value_id"])
    assert (UUID(str(row["company_id"])), row["is_active"], str(row["start_date"]), str(row["end_date"])) == (world.company, True, "2026-01-01", "2026-12-31")

  async def test_an_unknown_dimension_seeds_nothing(self, world: CommitWorld) -> None:
    await world.execute("DELETE FROM dimensions WHERE company_id = :c", c=world.company)
    assert refused(await world.approve("create_dimension_value", {"sie_dim_no": 12, "code": "X1", "name": "Custom"}), 400, None, "Okänd dimension 12")
    assert await world.count("dimensions") == 0
    await world.done("create_dimension_value", {"sie_dim_no": 6, "code": "P1", "name": "Projekt 1"})
    assert await world.count("dimensions", "sie_dim_no IN (1, 6)") == 2

  @pytest.mark.parametrize(
    ("params", "says"),
    [
      ({"code": 'has "quotes" and spaces'}, "Invalid code"),
      ({"start_date": "2026-02-01", "end_date": "2026-01-01"}, "Slutdatum får inte vara före startdatum"),
      ({"sie_dim_no": "x"}, "Invalid sie_dim_no"),
      ({"company_id": MISSING}, "nrecognized key"),
    ],
  )
  async def test_validates_the_params_again(self, world: CommitWorld, params: dict[str, Any], says: str) -> None:
    assert refused(await world.approve("create_dimension_value", {"sie_dim_no": 6, "code": "P1", "name": "x", **params}), 400, None, says)

  async def test_a_date_on_a_dimension_that_resets_every_year(self, world: CommitWorld) -> None:
    params = {"sie_dim_no": 1, "code": "KS01", "name": "Stockholm", "start_date": "2026-01-01"}
    approved = await world.approve("create_dimension_value", params)
    assert refused(approved, 400, "DIMENSION_VALUE_DATES_NOT_ALLOWED", "Start-/slutdatum är inte tillåtna")
    assert await world.count("dimension_values") == 0
    # An empty date is no date.
    await world.done("create_dimension_value", {**params, "start_date": " ", "end_date": None})

  async def test_a_failed_read_answers_the_databases_words(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    timeout = OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=Exception("canceling statement due to statement timeout"))
    monkeypatch.setattr(registers, "create_dimension_value", Calls(timeout))
    approved = await world.approve("create_dimension_value", {"sie_dim_no": 6, "code": "P012", "name": "Etapp 4"})
    assert refused(approved, 500, "UNKNOWN_ERROR", "canceling statement due to statement timeout")


LINE = {"description": "Hosting", "quantity": 1, "unit": "st", "unit_price": 100, "vat_rate": 25}


class TestCreateRecurringSchedule:
  async def staged(self, world: CommitWorld, **more: Any) -> dict[str, Any]:
    customer = await world.customer()
    return {"customer_id": customer, "name": "Månadsavgift", "day_of_month": 25, "start_date": "2999-09-25", "items": [dict(LINE)], **more}

  async def test_starts_on_the_stated_date(self, world: CommitWorld) -> None:
    data = await world.done("create_recurring_schedule", await self.staged(world))
    assert (data["next_run_date"], data["auto_send"], data["item_count"]) == ("2999-09-25", False, 1)
    assert str((await world.row("recurring_invoice_schedules", data["recurring_schedule_id"]))["next_run_date"]) == "2999-09-25"

  async def test_keeps_the_article_of_a_line(self, world: CommitWorld) -> None:
    await world.chart("3001")
    article = str((await world.done("create_article", {"name": "Hosting", "unit": "st", "price_excl_vat": 100, "vat_rate": 25}))["article_id"])
    data = await world.done("create_recurring_schedule", await self.staged(world, items=[{**LINE, "article_id": article}]))
    sql = "SELECT article_id::text FROM recurring_invoice_schedule_items WHERE schedule_id = CAST(:id AS uuid)"
    assert await scalars(world.session, sql, id=str(data["recurring_schedule_id"])) == [article]

  async def test_no_schedule_is_left_without_its_lines(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registers, "insert_rows", failing_insert(registers.insert_rows, "recurring_invoice_schedule_items"))
    assert refused(await world.approve("create_recurring_schedule", await self.staged(world)), 500, None, "division by zero")
    assert await world.count("recurring_invoice_schedules") == 0

  async def test_refuses_a_start_off_its_day_and_a_tampered_field(self, world: CommitWorld) -> None:
    staged = await self.staged(world)
    for change, says in (({"start_date": "2999-09-24"}, "day_of_month"), ({"company_id": "other-company"}, "nrecognized key")):
      assert refused(await world.approve("create_recurring_schedule", {**staged, **change}), 400, None, says)
    assert await world.count("recurring_invoice_schedules") == 0


class TestUpdateRecurringSchedule:
  @pytest.fixture(autouse=True)
  def today(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registers, "now_utc", lambda: datetime(2026, 7, 10, 12, tzinfo=UTC))

  async def schedule(self, world: CommitWorld, **columns: Any) -> str:
    staged = {"customer_id": await world.customer(), "name": "Månadsavgift", "day_of_month": 25, "start_date": "2999-01-25", "items": [dict(LINE)]}
    schedule = str((await world.done("create_recurring_schedule", staged))["recurring_schedule_id"])
    for name, value in columns.items():
      await world.execute(f"UPDATE recurring_invoice_schedules SET {name} = :value WHERE id = :id", value=value, id=schedule)
    return schedule

  async def update(self, world: CommitWorld, schedule: str, **changes: Any) -> dict[str, Any]:
    await world.done("update_recurring_schedule", {"schedule_id": schedule, "changes": changes})
    row = await world.row("recurring_invoice_schedules", schedule)
    return {**row, "next_run_date": str(row["next_run_date"])}

  async def lines(self, world: CommitWorld, schedule: str) -> list[str]:
    sql = "SELECT description FROM recurring_invoice_schedule_items WHERE schedule_id = CAST(:id AS uuid) ORDER BY sort_order"
    return await scalars(world.session, sql, id=schedule)

  async def test_a_pause_leaves_the_next_date(self, world: CommitWorld) -> None:
    row = await self.update(world, await self.schedule(world, last_run_warning="x"), status="paused")
    assert (row["status"], row["next_run_date"], row["last_run_warning"]) == ("paused", "2999-01-25", "x")

  @pytest.mark.parametrize(
    ("was", "becomes"),
    [
      (date(2020, 1, 25), "2026-07-25"),
      # Due today: strictly later, so an approval never sends in the same hour.
      (date(2026, 7, 10), "2026-07-25"),
      (date(2999, 1, 25), "2999-01-25"),
    ],
  )
  async def test_a_resume_rolls_only_a_date_that_passed(self, world: CommitWorld, was: date, becomes: str) -> None:
    schedule = await self.schedule(world, status="paused", next_run_date=was, last_run_warning="Kunden saknar e-post")
    row = await self.update(world, schedule, status="active")
    assert (row["status"], row["next_run_date"], row["last_run_warning"]) == ("active", becomes, None)

  async def test_a_resume_on_its_own_day_waits_for_the_next_month(self, world: CommitWorld) -> None:
    schedule = await self.schedule(world, status="paused", day_of_month=10, next_run_date=date(2026, 7, 10))
    assert (await self.update(world, schedule, status="active"))["next_run_date"] == "2026-08-10"

  async def test_a_stated_date_is_kept_and_a_stale_one_rolls_on_its_own_grid(self, world: CommitWorld) -> None:
    schedule = await self.schedule(world, interval_months=12)
    row = await self.update(world, schedule, day_of_month=20, next_run_date="2999-02-20")
    assert (row["day_of_month"], row["next_run_date"]) == (20, "2999-02-20")
    # Still a February 20 once it has passed: the chosen phase survives a slow approval.
    assert (await self.update(world, schedule, next_run_date="2020-02-20"))["next_run_date"] == "2027-02-20"

  async def test_refuses_what_a_schedule_cannot_hold(self, world: CommitWorld) -> None:
    schedule = await self.schedule(world)
    for changes, says in (
      ({"next_run_date": "2999-02-24"}, "day_of_month"),
      ({"auto_send": True}, "email"),
      ({"company_id": "other-company", "name": "X"}, "nrecognized key"),
      ({}, "At least one schedule field"),
    ):
      assert refused(await world.approve("update_recurring_schedule", {"schedule_id": schedule, "changes": changes}), 400, None, says)
    row = await world.row("recurring_invoice_schedules", schedule)
    assert (row["name"], row["auto_send"], str(row["next_run_date"])) == ("Månadsavgift", False, "2999-01-25")

  async def test_a_failed_line_puts_the_header_back(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    schedule = await self.schedule(world)
    params = {"schedule_id": schedule, "changes": {"name": "Nytt namn", "items": [{**LINE, "description": "Ny rad"}]}}
    monkeypatch.setattr(schedule_update, "insert_rows", failing_insert(schedule_update.insert_rows, "recurring_invoice_schedule_items"))
    assert refused(await world.approve("update_recurring_schedule", params), 500, None, "division by zero")
    assert ((await world.row("recurring_invoice_schedules", schedule))["name"], await self.lines(world, schedule)) == ("Månadsavgift", ["Hosting"])

  async def test_lines_that_cannot_be_put_back_are_said_to_be_half_saved(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    schedule = await self.schedule(world)
    params = {"schedule_id": schedule, "changes": {"name": "Nytt namn", "items": [{**LINE, "description": "Ny rad"}]}}
    monkeypatch.setattr(schedule_update, "insert_rows", failing_insert(schedule_update.insert_rows, "recurring_invoice_schedule_items", 2))
    assert refused(await world.approve("update_recurring_schedule", params), 500, "INVOICE_RECURRING_UPDATE_PARTIAL", "halvsparat")


class TestRetagLineDimensions:
  @pytest_asyncio.fixture(autouse=True)
  async def codes(self, world: CommitWorld) -> None:
    await world.settings(dimensions_enabled=True)
    for number, code in ((6, "P01"), (6, "P00"), (1, "KS01")):
      await world.done("create_dimension_value", {"sie_dim_no": number, "code": code, "name": code})

  async def line(self, world: CommitWorld, day: str = "2026-06-01", **dimensions: str) -> str:
    """A posted cost line, tagged with `dimensions` (d1, d6)."""
    bag = {name[1:]: code for name, code in dimensions.items()}
    await world.chart("1930", "5410")
    # An amount of its own: two equal verifikat on a day would ask for a confirmation.
    amount = next(amounts)
    lines = [
      {"account_number": "5410", "debit_amount": amount, "credit_amount": 0, "dimensions": bag},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": amount},
    ]
    entry = await world.done("create_voucher", {"entry_date": day, "description": "Köp", "lines": lines})
    sql = "SELECT id::text FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid) AND account_number = '5410'"
    return (await scalars(world.session, sql, id=str(entry["journal_entry_id"])))[0]

  async def tags(self, world: CommitWorld, *lines: str) -> list[dict[str, str]]:
    return [(await world.row("journal_entry_lines", line))["dimensions"] for line in lines]

  def staged(self, *lines: str, **more: Any) -> dict[str, Any]:
    return {"line_ids": list(lines), "dimensions": {"6": "P01"}, "reason": "Projektet saknades", **more}

  @pytest.mark.parametrize(
    ("change", "says"),
    [
      ({"line_ids": ["not-a-uuid"]}, "Invalid line_ids"),
      ({"line_ids": [f"00000000-0000-4000-8000-{n:012d}" for n in range(501)]}, "capped at 500"),
      ({"reason": None}, "Invalid reason"),
      # A retag never clears every dimension at once.
      ({"dimensions": {}}, "Invalid dimensions"),
      ({"mode": "append"}, "Invalid mode"),
    ],
  )
  async def test_validates_the_params_again(self, world: CommitWorld, change: dict[str, Any], says: str) -> None:
    assert refused(await world.approve("retag_line_dimensions", {**self.staged(MISSING), **change}), 400, None, says)

  async def test_counts_what_it_changed_and_what_was_so_already(self, world: CommitWorld) -> None:
    lines = [await self.line(world), await self.line(world, d1="KS01", d6="P01")]
    tags = {"1": "KS01", "6": "P01"}
    data = await world.done("retag_line_dimensions", self.staged(*lines, dimensions=tags, filter_summary="konto 5410"))
    assert data == {
      "outcome": "complete",
      "retagged": 1,
      "unchanged": 1,
      "failed_count": 0,
      "failed_by_reason": [],
      "failed": [],
      "mode": "replace",
      "dimensions": tags,
      "filter_summary": "konto 5410",
    }
    assert await self.tags(world, *lines) == [tags, tags]
    sql = "SELECT DISTINCT reason FROM dimension_retag_log WHERE company_id = :c"
    assert await scalars(world.session, sql, c=world.company) == ["Projektet saknades"]

  async def test_a_row_staged_before_the_mode_replaces_and_a_merge_keeps_the_rest(self, world: CommitWorld) -> None:
    lines = [await self.line(world, d1="KS01", d6="P00") for _ in range(2)]
    assert (await world.done("retag_line_dimensions", self.staged(lines[0])))["mode"] == "replace"
    assert (await world.done("retag_line_dimensions", self.staged(lines[1], mode="merge")))["mode"] == "merge"
    assert await self.tags(world, *lines) == [{"6": "P01"}, {"1": "KS01", "6": "P01"}]

  async def test_an_empty_code_takes_that_dimension_off(self, world: CommitWorld) -> None:
    line = await self.line(world, d1="KS01", d6="P01")
    data = await world.done("retag_line_dimensions", self.staged(line, dimensions={"6": ""}, mode="merge"))
    assert (data["retagged"], data["failed_count"], await self.tags(world, line)) == (1, 0, [{"1": "KS01"}])

  async def test_goes_on_past_a_line_the_retag_refuses(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """The period was locked after the lock was read: the retag itself is the gate."""
    first, second = await self.line(world), await self.line(world, "2026-03-01")
    await world.execute("UPDATE company_settings SET bookkeeping_locked_through = '2026-03-31' WHERE company_id = :c", c=world.company)
    monkeypatch.setattr(retag_service, "retag_block_of", lambda *_: None)
    data = await world.done("retag_line_dimensions", self.staged(MISSING, second, first))
    assert (data["outcome"], data["retagged"], data["failed_count"]) == ("partial", 1, 2)
    unknown, locked = data["failed"]
    assert unknown == {"line_id": MISSING, "error": "Verifikationsraden hittades inte.", "reason": "line_not_found"}
    assert (locked["line_id"], locked["reason"], locked["entry_date"]) == (second, "refused", "2026-03-01")
    assert await self.tags(world, first, second) == [{"6": "P01"}, {}]

  async def test_names_what_lies_behind_the_lock_date(self, world: CommitWorld) -> None:
    locked, open_ = await self.line(world, "2026-03-01"), await self.line(world, "2026-04-02")
    await world.execute("UPDATE company_settings SET bookkeeping_locked_through = '2026-03-31' WHERE company_id = :c", c=world.company)
    data = await world.done("retag_line_dimensions", self.staged(locked, open_, mode="merge"))
    message = "Bokföringen är låst t.o.m. 2026-03-31: använd rättelseverifikat (storno)."
    assert (data["outcome"], data["retagged"]) == ("partial", 1)
    assert data["failed"] == [{"line_id": locked, "error": message, "reason": "company_lock_date", "entry_date": "2026-03-01"}]
    (group,) = data["failed_by_reason"]
    assert (group["reason"], group["lines"], group["date_from"], group["date_to"]) == ("company_lock_date", 1, "2026-03-01", "2026-03-01")
    assert data["warning"].startswith("PARTIAL: 1 of 2 lines were NOT tagged (1 company_lock_date, 2026-03-01)")
    assert await self.tags(world, locked, open_) == [{}, {"6": "P01"}]

  async def test_a_closed_year_is_named_as_closed(self, world: CommitWorld) -> None:
    lines = [await self.line(world), await self.line(world)]
    await world.execute("UPDATE fiscal_periods SET is_closed = true, locked_at = now() WHERE id = :id", id=world.tenant.fiscal_period_id)
    approved = await world.approve("retag_line_dimensions", self.staged(*lines, mode="merge"))
    assert refused(approved, 400, "DIMENSION_RETAG_FAILED", "Ingen rad kunde taggas om (2 rader misslyckades)")
    (group,) = approved.data["failed_by_reason"]
    assert (group["reason"], group["lines"]) == ("period_closed", 2)
    assert group["message"] == "Perioden är stängd: använd rättelseverifikat (storno) för att ändra dimensioner."

  async def test_locks_that_cannot_be_read_hand_it_back(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    line = await self.line(world)
    monkeypatch.setattr(retag_service, "fetch_retag_lock_facts", database_failure)
    assert refused(await world.approve("retag_line_dimensions", self.staged(line, mode="merge")), 503, None, "kunde inte läsas", kept="pending")
    assert await self.tags(world, line) == [{}]

  async def test_echoes_twenty_failures_and_counts_them_all(self, world: CommitWorld) -> None:
    unknown = [f"00000000-0000-4000-8000-{n:012d}" for n in range(22)]
    data = await world.done("retag_line_dimensions", self.staged(await self.line(world), *unknown))
    assert (data["retagged"], data["failed_count"], len(data["failed"])) == (1, 22, 20)
    assert [(group["reason"], group["lines"]) for group in data["failed_by_reason"]] == [("line_not_found", 22)]


class TestSalesOrders:
  ITEM = {"description": "Konsulttimmar", "quantity": 10, "unit": "tim", "unit_price": 100, "vat_rate": 25}

  async def staged(self, world: CommitWorld, **more: Any) -> dict[str, Any]:
    return {"customer_id": await world.customer(), "order_date": "2026-09-01", "currency": "SEK", "items": [self.ITEM], **more}

  async def order(self, world: CommitWorld, *, confirmed: bool = True) -> tuple[str, str]:
    """An order and its one line."""
    order = str((await world.done("create_sales_order", await self.staged(world)))["sales_order_id"])
    if confirmed:
      await world.done("transition_sales_order", {"sales_order_id": order, "action": "confirm"})
    (line,) = await scalars(world.session, "SELECT id::text FROM sales_order_items WHERE sales_order_id = CAST(:id AS uuid)", id=order)
    return order, line

  @pytest_asyncio.fixture
  async def created(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    created = Calls()
    monkeypatch.setattr(event_bus, "emit", created)
    return created

  def announced(self, emitted: Calls) -> list[str]:
    return [str(args[0].payload.invoice["id"]) for args, _ in emitted.seen if args[0].type == "invoice.created"]

  async def test_keeps_the_staged_marking(self, world: CommitWorld) -> None:
    data = await world.done("create_sales_order", await self.staged(world, invoice_marking="PO-4711"))
    assert (data["status"], float(data["total"])) == ("draft", 1250)
    assert (await world.row("sales_orders", data["sales_order_id"]))["invoice_marking"] == "PO-4711"

  async def test_refuses_an_unknown_customer_and_tampered_params(self, world: CommitWorld) -> None:
    approved = await world.approve("create_sales_order", await self.staged(world, customer_id=MISSING))
    assert refused(approved, 404, "CUSTOMER_NOT_FOUND", "")
    assert approved.data == {"customerId": MISSING}
    assert refused(await world.approve("create_sales_order", await self.staged(world, customer_id="not-a-uuid")), 400, None, "customer_id")
    order, line = await self.order(world)
    assert refused(await world.approve("transition_sales_order", {"sales_order_id": order, "action": "complete"}), 400, None, "action")
    pick = {"sales_order_id": order, "lines": [{"sales_order_item_id": line, "quantity": 0}]}
    assert refused(await world.approve("create_invoice_from_sales_order", pick), 400, None, "lines.0.quantity")
    assert await world.count("invoices") == 0

  async def test_a_database_failure_answers_its_words(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registers, "create_sales_order", Calls(registers.ServiceResult(ok=False, db_error=Exception("connection reset"))))
    assert refused(await world.approve("create_sales_order", await self.staged(world)), 500, None, "connection reset")

  async def test_delivers_a_part_and_never_more_than_was_ordered(self, world: CommitWorld) -> None:
    order, line = await self.order(world)
    params = {"sales_order_id": order, "delivery_date": "2026-09-02", "lines": [{"sales_order_item_id": line, "delivered_qty": 4}]}
    data = await world.done("register_sales_order_delivery", params)
    assert (str(data["last_delivery_date"]), data["delivery_progress"], data["status"]) == ("2026-09-02", "partial", "confirmed")
    params["lines"][0]["delivered_qty"] = 11
    approved = await world.approve("register_sales_order_delivery", params)
    assert refused(approved, 400, "SALES_ORDER_OVER_DELIVERED", "")
    assert (str(approved.data["sales_order_item_id"]), float(approved.data["quantity"])) == (line, 10)
    assert float((await world.row("sales_order_items", line))["delivered_qty"]) == 4

  async def test_invoices_what_there_is_and_says_so(self, world: CommitWorld, created: Calls) -> None:
    order, _ = await self.order(world)
    # Nothing is delivered yet.
    nothing = await world.approve("create_invoice_from_sales_order", {"sales_order_id": order, "mode": "delivered"})
    assert refused(nothing, 409, "SALES_ORDER_NOTHING_TO_INVOICE", "")
    assert self.announced(created) == []
    params = {"sales_order_id": order, "mode": "remaining", "invoice_date": "2026-09-02", "due_date": "2026-10-02"}
    data = await world.done("create_invoice_from_sales_order", params)
    assert (data["order_status"], data["invoicing_progress"], data["invoice_number"]) == ("completed", "full", None)
    assert str((await world.row("invoices", data["invoice_id"]))["due_date"]) == "2026-10-02"
    assert self.announced(created) == [str(data["invoice_id"])]

  async def test_an_order_with_an_invoice_is_not_cancelled(self, world: CommitWorld) -> None:
    order, line = await self.order(world)
    data = await world.done("create_invoice_from_sales_order", {"sales_order_id": order, "lines": [{"sales_order_item_id": line, "quantity": 4}]})
    assert (data["order_status"], data["invoicing_progress"], float(data["total"])) == ("confirmed", "partial", 500)
    approved = await world.approve("transition_sales_order", {"sales_order_id": order, "action": "cancel"})
    assert refused(approved, 409, "SALES_ORDER_HAS_INVOICES", "akturor")
    assert (await world.row("sales_orders", order))["status"] == "confirmed"

  async def test_a_failed_event_leaves_the_draft(self, world: CommitWorld, created: Calls) -> None:
    order, _ = await self.order(world)
    created.result = RuntimeError("bus down")
    data = await world.done("create_invoice_from_sales_order", {"sales_order_id": order})
    assert self.announced(created) == [str(data["invoice_id"])]
    assert (await world.row("invoices", data["invoice_id"]))["status"] == "draft"


class TestUpdateInvoice:
  ITEM = {"description": "Konsultation", "quantity": 2, "unit": "tim", "unit_price": 1000, "vat_rate": 25}

  async def draft(self, world: CommitWorld, **more: Any) -> str:
    staged = {"customer_id": await world.customer(), "invoice_date": "2026-07-01", "due_date": "2026-07-31", "currency": "SEK"}
    return str((await world.done("create_invoice", {**staged, "items": [{**self.ITEM, "quantity": 1, "unit_price": 100}], **more}))["invoice_id"])

  async def update(self, world: CommitWorld, invoice: str, **changes: Any) -> dict[str, Any]:
    return await world.done("update_invoice", {"invoice_id": invoice, "changes": changes})

  async def items(self, world: CommitWorld, invoice: str) -> list[dict[str, Any]]:
    sql = "SELECT row_to_json(i) FROM invoice_items i WHERE invoice_id = CAST(:id AS uuid) ORDER BY sort_order"
    return await scalars(world.session, sql, id=invoice)

  async def test_an_open_quote_stays_open(self, world: CommitWorld) -> None:
    quote = await self.draft(world, document_type="quote", valid_until="2026-07-31")
    before = await world.row("invoices", quote)
    data = await self.update(world, quote, items=[self.ITEM])
    assert (float(data["subtotal"]), float(data["vat_amount"]), float(data["total"])) == (2000, 500, 2500)
    after = await world.row("invoices", quote)
    kept = ("status", "quote_status", "valid_until", "invoice_number")
    assert [after[name] for name in kept] == [before[name] for name in kept]
    assert (after["quote_status"], str(after["valid_until"])) == ("open", "2026-07-31")

  async def test_writes_a_staged_qr_mode_and_leaves_one_it_does_not_name(self, world: CommitWorld) -> None:
    invoice = await self.draft(world)
    for changes, mode in (({"qr_mode": "swish"}, "swish"), ({"notes": "Uppdaterad anteckning"}, "swish"), ({"qr_mode": None}, None)):
      data = await self.update(world, invoice, **changes)
      assert ((await world.row("invoices", invoice))["qr_mode"], float(data["total"]), data["items_replaced"]) == (mode, 125, False)
    assert (await world.row("invoices", invoice))["notes"] == "Uppdaterad anteckning"

  async def test_a_draft_that_was_sent_meanwhile_is_left(self, world: CommitWorld) -> None:
    invoice = await self.draft(world)
    await world.execute("UPDATE invoices SET status = 'sent', invoice_number = 'F-1' WHERE id = :id", id=invoice)
    approved = await world.approve("update_invoice", {"invoice_id": invoice, "changes": {"notes": "x"}})
    assert refused(approved, 409, None, "inte längre ett redigerbart utkast")
    assert (await world.row("invoices", invoice))["notes"] is None

  async def test_a_draft_that_gained_a_verifikat_is_left(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """invoices_draft_has_no_verifikat refuses such a row, so the read is made to answer one."""
    invoice, read = await self.draft(world), invoices.read_row

    async def booked(session: AsyncSession, sql: str, params: Any) -> tuple[dict[str, Any] | None, Any]:
      row, error = await read(session, sql, params)
      return ({**row, "journal_entry_id": MISSING} if row and "FROM invoices" in sql else row), error

    monkeypatch.setattr(invoices, "read_row", booked)
    approved = await world.approve("update_invoice", {"invoice_id": invoice, "changes": {"notes": "x"}})
    assert refused(approved, 409, None, "inte längre ett redigerbart utkast")

  async def test_a_rate_sweden_does_not_have_is_refused(self, world: CommitWorld) -> None:
    invoice = await self.draft(world)
    approved = await world.approve("update_invoice", {"invoice_id": invoice, "changes": {"items": [{**self.ITEM, "vat_rate": 19}]}})
    assert refused(approved, 400, None, "")
    assert float((await world.row("invoices", invoice))["total"]) == 125

  async def test_keeps_the_article_and_the_account_of_a_line(self, world: CommitWorld) -> None:
    await world.chart("3001", "3041")
    article = str((await world.done("create_article", {"name": "Konsulttimme", "unit": "tim", "price_excl_vat": 1200, "vat_rate": 25}))["article_id"])
    invoice = await self.draft(world)
    item = {**self.ITEM, "quantity": 3, "unit_price": 1200, "article_id": article, "revenue_account": "3041"}
    data = await self.update(world, invoice, items=[item])
    assert (float(data["subtotal"]), float(data["vat_amount"]), float(data["total"]), data["items_replaced"]) == (3600, 900, 4500, True)
    (row,) = await self.items(world, invoice)
    assert (row["article_id"], row["revenue_account"], float(row["quantity"]), float(row["vat_rate"])) == (article, "3041", 3, 25)

  async def test_new_lines_may_not_drop_the_kundorder(self, world: CommitWorld) -> None:
    orders = TestSalesOrders()
    order, line = await orders.order(world)
    invoice = str((await world.done("create_invoice_from_sales_order", {"sales_order_id": order}))["invoice_id"])
    approved = await world.approve("update_invoice", {"invoice_id": invoice, "changes": {"items": [self.ITEM]}})
    assert refused(approved, 409, "INVOICE_UPDATE_DROPS_ORDER_LINK", "kundorder")
    (kept,) = await self.items(world, invoice)
    assert (kept["sales_order_item_id"], kept["description"]) == (line, "Konsulttimmar")
    # A change of the header alone reads the stored lines back with their link.
    data = await self.update(world, invoice, notes="Ny anteckning")
    (kept,) = await self.items(world, invoice)
    assert (data["items_replaced"], data["item_count"], kept["sales_order_item_id"]) == (False, 1, line)

  @pytest.mark.parametrize(
    ("changes", "says"), [({"status": "paid", "notes": "x"}, "nrecognized key"), ({}, "At least one invoice field"), ({"items": []}, "At least one item")]
  )
  async def test_refuses_what_an_edit_may_not_name(self, world: CommitWorld, changes: dict[str, Any], says: str) -> None:
    assert refused(await world.approve("update_invoice", {"invoice_id": MISSING, "changes": changes}), 400, None, says)
