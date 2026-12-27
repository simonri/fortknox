"""The build of the simulated company around the MCP tools, which mcp has not ported yet: the company, the supplier
invoices and the stock counts go through the real doors into a database that commits, and a stand-in answers for the
tools. The whole build waits for api.mcp.service.execute_gnubok_tool."""

import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.cli.closing import app
from api.common import fetch as fetch_module
from api.common.db.postgres import create_async_engine, create_async_sessionmaker
from api.mcp import service as mcp_service
from api.salary.tax_tables import fetch_tax_table_rates
from api.settings import settings
from api.tests.closing.ledger_balances import fake_trial_balance
from api.tests.fixtures.pg import insert_user
from api.tests.fixtures.scratch import scratch_database
from api.tests.sim.answer_key import compute_answer_key
from api.tests.sim.build import SimState, _confirming_duplicate, build_sim_company
from api.tests.sim.clock import sim_clock
from api.tests.sim.doors import SimDoors, SimRefusal
from api.tests.sim.generate import BankFee, Purchase, PurchaseLine, PurchasePayment, SimEvent, SimPlan, StockCount, generate_company
from api.tests.sim.network import sim_network
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from typer.testing import CliRunner

type Sessions = async_sessionmaker[AsyncSession]

RENT = Purchase(
  date="2024-02-01",
  id="purchase-1",
  supplier="landlord",
  number="LAN-1",
  due_date="2024-03-02",
  lines=(PurchaseLine("Lokalhyra", "5010", 14_000, 25),),
)
CLOUD = Purchase(
  date="2024-02-09",
  id="purchase-2",
  supplier="cloud-ie",
  number="CLO-2",
  due_date="2024-03-10",
  lines=(PurchaseLine("Molntjänster", "6540", 2_000, 0),),
)


def plan_with(*events: SimEvent) -> SimPlan:
  return replace(generate_company(1, "small"), customers=[], employees=[], events=list(events))


class ToolStandIn:
  """Stages and approves like the server; only the supplier register and the fiscal years are real."""

  def __init__(self) -> None:
    self.calls: list[tuple[str, dict[str, Any]]] = []
    self.staged: dict[str, dict[str, Any]] = {}

  async def __call__(self, session: AsyncSession, name: str, args: dict[str, Any], company_id: str, user_id: str, actor: dict[str, Any]) -> dict[str, Any]:
    assert args.pop("__keyScopes") == []
    assert actor == {"type": "api_key"}
    if name == "gnubok_approve_pending_operation":
      return {"status": "committed", "data": self.staged.pop(args["operation_id"])}
    if name == "gnubok_list_fiscal_periods":
      rows = await session.execute(text("SELECT id::text FROM fiscal_periods WHERE company_id = :c"), {"c": UUID(company_id)})
      return {"periods": [{"id": id_} for id_ in rows.scalars()]}
    self.calls.append((name, args))
    operation_id = str(uuid4())
    data: dict[str, Any] = {"journal_entry_id": f"entry-{len(self.calls)}", "transaction_id": f"row-{len(self.calls)}"}
    if name == "gnubok_create_supplier":
      data["supplier_id"] = str(uuid4())
      await session.execute(
        text("INSERT INTO suppliers (id, company_id, user_id, name, supplier_type, country, vat_number) VALUES (:id, :c, :u, :n, :t, :country, :vat)"),
        {
          "id": UUID(data["supplier_id"]),
          "c": UUID(company_id),
          "u": UUID(user_id),
          "n": args["name"],
          "t": args["supplier_type"],
          "country": args["country"],
          "vat": args.get("vat_number"),
        },
      )
    self.staged[operation_id] = data
    if name == "gnubok_create_transactions":
      return {"operations": [{"operation_id": operation_id}]}
    return {"operation_id": operation_id}

  def args_of(self, name: str) -> list[dict[str, Any]]:
    return [args for called, args in self.calls if called == name]


@pytest.fixture(scope="module")
def database(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "sim") as url:
    yield url


@pytest_asyncio.fixture
async def sessions(database: str) -> AsyncIterator[Sessions]:
  engine = create_async_engine(dsn=database, application_name="test_sim", pool_size=1, pool_recycle=settings.DATABASE_POOL_RECYCLE_SECONDS)
  yield create_async_sessionmaker(engine)
  await engine.dispose()


@pytest_asyncio.fixture
async def owner(sessions: Sessions) -> UUID:
  async with sessions() as session, session.begin():
    return await insert_user(session)


@pytest.fixture
def tools(monkeypatch: pytest.MonkeyPatch) -> ToolStandIn:
  fake_trial_balance(monkeypatch)
  stand_in = ToolStandIn()
  monkeypatch.setattr(mcp_service, "execute_gnubok_tool", stand_in)
  return stand_in


async def build(sessions: Sessions, owner: UUID, plan: SimPlan, until: str | None = None) -> SimState:
  with sim_network():
    return await build_sim_company(plan, compute_answer_key(plan), sessions=sessions, user_id=owner, until=until)


async def posted(sessions: Sessions, state: SimState) -> list[tuple[date, str, Decimal]]:
  """What is posted on the company, debit positive: (day, account, amount)."""
  async with sessions() as session:
    rows = await session.execute(
      text(
        """SELECT e.entry_date, l.account_number, l.debit_amount - l.credit_amount
        FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id
        WHERE e.company_id = :c AND e.status = 'posted' ORDER BY e.entry_date, e.voucher_number, l.account_number"""
      ),
      {"c": UUID(state.company_id)},
    )
    return [(day, account, amount) for day, account, amount in rows]


@pytest.mark.asyncio
class TestBuildSimCompany:
  async def test_the_company_registers_its_supplier_invoices_and_counts_its_stock(self, sessions: Sessions, owner: UUID, tools: ToolStandIn) -> None:
    count = StockCount(date="2024-12-31", year=2024, value=40_000)
    state = await build(sessions, owner, plan_with(RENT, CLOUD, PurchasePayment(date="2024-02-05", purchase_id="purchase-1"), count))

    assert (state.events, state.until, state.user_id) == (4, None, str(owner))
    entries = await posted(sessions, state)
    rent = [(account, amount) for day, account, amount in entries if day == date(2024, 2, 1)]
    assert rent == [("2440", -17_500), ("2641", 3_500), ("5010", 14_000)]
    cloud = {account: amount for day, account, amount in entries if day == date(2024, 2, 9)}
    assert (cloud["2440"], cloud["2614"], cloud["2645"]) == (-2_000, -500, 500)
    stock = [(account, amount) for day, account, amount in entries if day == date(2024, 12, 31)]
    assert sorted(amount for _, amount in stock) == [-40_000, 40_000]

    # The payment takes the gross the register answered, and its bank row is linked to the verifikat.
    [voucher] = tools.args_of("gnubok_create_voucher")
    assert voucher["lines"] == [{"account_number": "2440", "debit_amount": 17_500}, {"account_number": "1930", "credit_amount": 17_500}]
    [link] = tools.args_of("gnubok_bulk_book_transactions")
    assert link["tx_ids"][0].startswith("row-")
    assert link["existing_journal_entry_id"].startswith("entry-")
    async with sessions() as session:
      row = await session.execute(
        text(
          """SELECT c.name, c.org_number, f.id::text, p.active_company_id::text FROM companies c
          JOIN fiscal_periods f ON f.company_id = c.id JOIN user_preferences p ON p.user_id = :u WHERE c.id = :c"""
        ),
        {"c": UUID(state.company_id), "u": owner},
      )
      assert tuple(row.one()) == ("Simulerat Konsult AB", "5566778899", state.fiscal_periods[2024], state.company_id)

  async def test_gives_the_earlier_years_their_base_amounts_on_the_rates_of_2026(self, sessions: Sessions, owner: UUID, tools: ToolStandIn) -> None:
    await build(sessions, owner, plan_with())
    async with sessions() as session:
      rows = await session.execute(
        text("SELECT config_year, prisbasbelopp, inkomstbasbelopp, avgifter_total FROM salary_payroll_config WHERE config_year <= 2026 ORDER BY 1")
      )
      years = {year: (pbb, ibb, avgifter) for year, pbb, ibb, avgifter in rows}
    assert years[2024] == (57_300, 76_200, years[2026][2])
    assert years[2025] == (58_800, 80_600, years[2026][2])

  async def test_stops_after_the_day_it_is_told(self, sessions: Sessions, owner: UUID, tools: ToolStandIn) -> None:
    state = await build(sessions, owner, plan_with(RENT, CLOUD), until="2024-02-01")
    assert (state.events, state.until) == (1, "2024-02-01")
    assert {day for day, _, _ in await posted(sessions, state)} == {date(2024, 2, 1)}

  async def test_a_refusal_names_the_event_and_the_reason(self, sessions: Sessions, owner: UUID, tools: ToolStandIn) -> None:
    with pytest.raises(SimRefusal, match="(?s)^2024-02-01 purchase: supplier invoice purchase-1 refused: .*\n.*LAN-1"):
      await build(sessions, owner, plan_with(RENT, RENT))

  async def test_a_payment_the_guard_takes_for_a_duplicate_is_confirmed(self) -> None:
    async def refused() -> dict[str, Any]:
      raise ValueError("Möjlig dubbelbokning")

    async def broken() -> dict[str, Any]:
      raise ValueError("Perioden är låst")

    async def confirmed(refusal: str) -> dict[str, Any]:
      return {"confirmed": refusal}

    assert await _confirming_duplicate(refused, confirmed) == {"confirmed": "Möjlig dubbelbokning"}
    with pytest.raises(ValueError, match="låst"):
      await _confirming_duplicate(broken, confirmed)


@pytest.mark.asyncio
class TestDoors:
  @pytest.mark.parametrize(
    ("answers", "message"),
    [
      ([{"error": "nej"}], 'gnubok_x staged nothing: {"error": "nej"}'),
      ([{"operation_id": "op"}, {"status": "rejected"}], 'gnubok_x was not committed: {"status": "rejected"}'),
    ],
  )
  async def test_a_write_that_did_not_happen_stops_the_build(
    self, sessions: Sessions, monkeypatch: pytest.MonkeyPatch, answers: list[dict[str, Any]], message: str
  ) -> None:
    async def answer(*_: object) -> dict[str, Any]:
      return answers.pop(0)

    monkeypatch.setattr(mcp_service, "execute_gnubok_tool", answer)
    with pytest.raises(SimRefusal) as refusal:
      await SimDoors(sessions, uuid4(), uuid4()).write("gnubok_x")
    assert str(refusal.value) == message


class TestClock:
  def test_the_process_lives_on_the_day_of_the_event(self) -> None:
    with sim_clock("2024-01-02") as set_sim_day:
      assert datetime.now(UTC) == datetime(2024, 1, 2, 12, tzinfo=UTC)
      set_sim_day("2025-07-01")
      assert date.today() == date(2025, 7, 1)
    assert datetime.now(UTC).year >= 2026


@pytest.mark.asyncio
class TestNetwork:
  async def test_answers_the_official_tax_tables(self) -> None:
    with sim_network():
      table = await fetch_tax_table_rates(2024, 30, 1)
    assert table["source"] == "api"
    assert next(rate["taxAmount"] for rate in table["rates"] if rate["incomeFrom"] <= 42_000 <= rate["incomeTo"]) == 8_968
    percents = [rate["taxPercent"] for rate in table["rates"] if rate["kind"] == "percent"]
    assert percents
    assert max(percents) < 100

  async def test_calls_every_vat_number_valid(self) -> None:
    with sim_network():
      answer = await fetch_module.fetch("https://ec.europa.eu/taxation_customs/vies/rest-api/ms/DE/vat/999999999")
      assert json.loads(await answer.aread())["isValid"] is True

  async def test_reaches_nothing_else(self) -> None:
    with sim_network():
      with pytest.raises(httpx.ConnectError, match=r"no network outside this machine \(example.com\)"):
        await fetch_module.fetch("https://example.com/")
      with pytest.raises(httpx.ConnectError, match="no network"), httpx.Client() as client:
        client.get("https://example.com/")


class TestCommand:
  @pytest.fixture(autouse=True)
  def _somewhere_else(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    for name in ("SIM_SEED", "SIM_SCALE", "SIM_POSTGRES_DB", "SIM_USER_ID", "SIM_PERSONNUMMER_KEY"):
      monkeypatch.delenv(name, raising=False)

  def test_refuses_a_database_elsewhere(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTGRES_HOST", "db.fortknox.example")
    result = CliRunner().invoke(app, ["sim-build"])
    assert (result.exit_code, result.stderr) == (1, "refusing a database elsewhere: db.fortknox.example\n")

  def test_never_resets_a_database_of_the_users(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIM_POSTGRES_DB", "fortknox")
    result = CliRunner().invoke(app, ["sim-build", "--reset"])
    assert (result.exit_code, "go together" in result.stderr) == (1, True)
    monkeypatch.setenv("SIM_USER_ID", str(uuid4()))
    result = CliRunner().invoke(app, ["sim-build", "--reset"])
    assert (result.exit_code, "never the one SIM_POSTGRES_DB names" in result.stderr) == (1, True)


@pytest.mark.asyncio
@pytest.mark.needs_stub("api.mcp.service.execute_gnubok_tool")
async def test_the_small_company_lives_through_its_first_quarter(sessions: Sessions, owner: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "0" * 64)
  plan = generate_company(20240101, "small")
  state = await build(sessions, owner, replace(plan, events=[event for event in plan.events if event.date <= "2024-03-31"]))
  assert state.salary_runs.keys() == {"2024-01", "2024-02", "2024-03"}
  assert any(isinstance(event, BankFee) for event in plan.events[: state.events])
