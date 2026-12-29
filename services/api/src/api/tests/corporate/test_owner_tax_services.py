"""Port of src/lib/bolaget/owner-tax/__tests__/services.test.ts (16), on real rows where the TS mocked the tables: the K10 year from the
aktiebok, dividends, payroll and the owner's inputs; the owner loan register's writes with the låneförbud warnings; KU20's recipients. The
aktiebok, the register's people and the insiders of the loans are answered as the TS answered them. Below it, what the TS mocked away: the
payroll's cash pay and the insiders of a day."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext
from api.corporate import people, register_state, share_register
from api.corporate.capital import ku31
from api.corporate.http import data_response
from api.corporate.owner_tax import insiders, ku20, loans
from api.corporate.owner_tax.k10 import load_k10_year, save_k10_inputs
from api.corporate.owner_tax.payroll import load_payroll_cash_pay
from api.corporate.register_state import ShareRegisterError
from api.tests.bookkeeping.conftest import answers
from api.tests.fixtures.payroll import insert_employee, insert_row, insert_run_employee, insert_salary_run
from api.tests.fixtures.pg import scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NO_FIGURES = "00000000-0000-4000-8000-00000000ffff"


class World:
  """An aktiebolag Anna founded; she kept 600 of its 1 000 shares and sold 400 to Holding AB. Bo owns none."""

  def __init__(self, session: AsyncSession, ctx: OperationContext, parties: Sequence[str], class_id: str) -> None:
    self.session, self.ctx, self.class_id = session, ctx, class_id
    self.anna, self.bo, self.holding = parties
    self.asked: list[str | None] = []
    self.sale = {"transfer_reason": "kop", "price_total": Decimal(400_000)}
    self.more_events: list[dict[str, Any]] = []

  def event(self, number: int, day: str, kind: str, giver: str | None, receiver: str, start: int, end: int, **over: Any) -> dict[str, Any]:
    entry = {"id": f"ev-{number}", "event_number": number, "event_date": day, "kind": kind, "from_party_id": giver, "to_party_id": receiver}
    return {**entry, "range_start": start, "range_end": end, "transfer_reason": None, "price_total": None, "corrects_event_id": None, **over}

  def register(self) -> dict[str, Any]:
    def holder(party_id: str, start: int, end: int) -> dict[str, Any]:
      shares = end - start + 1
      held = {"share_class_id": self.class_id, "party_id": party_id, "range_start": start, "range_end": end}
      return {"party_id": party_id, "shares": shares, "votes": shares, "ranges": [held]}

    events = [
      self.event(1, "2020-01-10", "bildande", None, self.anna, 1, 1_000, price_total=Decimal(25_000)),
      self.event(2, "2024-06-01", "overlatelse", self.anna, self.holding, 601, 1_000, **self.sale),
      *self.more_events,
    ]
    holders = [holder(self.anna, 1, 600), holder(self.holding, 601, 1_000)]
    return {"events": events, "summary": {"total_shares": 1_000, "total_votes": 1_000, "holders": holders}, "parties": self.parties()}

  def parties(self) -> dict[str, Any]:
    def party(party_id: str, name: str, kind: str = "person", org: str | None = None, masked: str | None = None) -> dict[str, Any]:
      row = {"party_id": party_id, "name": name, "kind": kind, "org_number": org, "personnummer_masked": masked}
      return {**row, "foreign_id_masked": None, "birth_date": None, "address": None, "email": None}

    return {
      self.anna: party(self.anna, "Anna Ek", masked="XXXXXXXX-1234"),
      self.bo: party(self.bo, "Bo Ek"),
      self.holding: party(self.holding, "Holding AB", "company", "5560000000"),
    }

  async def run(self, sql: str, **params: Any) -> None:
    await self.session.execute(text(sql), {"c": self.ctx.company_id, **params})

  async def count(self, table: str) -> int:
    counted: int = await scalar(self.session, f"SELECT count(*) FROM {table} WHERE company_id = :c", c=self.ctx.company_id)
    return counted

  async def dividend(self, status: str, payment_date: str, *split: tuple[str, int]) -> None:
    """`split`: (holder, shares), 100 kr per share."""
    sql = """INSERT INTO dividends (company_id, decided_on, decided_by, total_amount, amount_per_share, record_date, record_date_basis,
        payment_date, created_by)
      VALUES (:c, :d, 'arsstamma', 100000, 100, :d, 'decision_date', :d, :u) RETURNING id"""
    paid_on = date.fromisoformat(payment_date)
    dividend_id = await scalar(self.session, sql, c=self.ctx.company_id, u=self.ctx.user_id, d=paid_on)
    for party_id, shares in split:
      insert = "INSERT INTO dividend_distributions (company_id, dividend_id, party_id, share_count, amount) VALUES (:c, :d, :p, :s, :a)"
      await self.run(insert, d=dividend_id, p=UUID(party_id), s=shares, a=shares * 100)
    if status == "paid":
      await self.run("UPDATE dividends SET status = 'paid', paid_on = :d WHERE company_id = :c AND id = :i", d=paid_on, i=dividend_id)

  async def employee(self, first_name: str, last_name: str, **over: Any) -> UUID:
    return await insert_employee(self.session, self.ctx.company_id, self.ctx.user_id, first_name=first_name, last_name=last_name, **over)

  async def salary(self, pay: dict[UUID, Any], *, payment_date: date = date(2025, 6, 25), status: str = "paid", **over: Any) -> None:
    period = {"period_year": payment_date.year, "period_month": payment_date.month, "payment_date": payment_date}
    run_id = await insert_salary_run(self.session, self.ctx.company_id, self.ctx.user_id, **period)
    for employee_id, gross in pay.items():
      await insert_run_employee(self.session, self.ctx.company_id, run_id, employee_id, gross_salary=gross, **over)
    await self.run("UPDATE salary_runs SET status = :s WHERE company_id = :c AND id = :i", s=status, i=run_id)

  async def loan(self, party_id: str, **over: Any) -> str:
    row = {"party_id": UUID(party_id), "direction": "borrows", "account": "2893", "principal": 200_000, "outstanding": 200_000}
    row = {**row, "interest_rate": 5, "start_date": date(2026, 3, 1), **over}
    sql = f"INSERT INTO owner_loans (company_id, {', '.join(row)}) VALUES (:c, {', '.join(f':{k}' for k in row)}) RETURNING id"
    return str(await scalar(self.session, sql, c=self.ctx.company_id, **row))

  async def interest(self, loan_id: str, amount: str, tax: int) -> None:
    sql = "INSERT INTO owner_loan_interest (company_id, owner_loan_id, income_year, interest_amount, tax_withheld) VALUES (:c, :l, 2026, :i, :t)"
    await self.run(sql, l=UUID(loan_id), i=Decimal(amount), t=tax)


@pytest_asyncio.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> World:
  seeded = await seed_company(session)
  insert = "INSERT INTO parties (company_id, user_id, display_name, kind) VALUES (:c, :u, :n, :k) RETURNING id"
  people_of = (("Anna Ek", "person"), ("Bo Ek", "person"), ("Holding AB", "company"))
  parties = [str(await scalar(session, insert, c=seeded.company_id, u=seeded.user_id, n=name, k=kind)) for name, kind in people_of]
  class_id = str(await scalar(session, "INSERT INTO share_classes (company_id, code) VALUES (:c, 'A') RETURNING id", c=seeded.company_id))
  ctx = OperationContext(session=session, company_id=seeded.company_id, user_id=seeded.user_id, log=structlog.get_logger())
  world = World(session, ctx, parties, class_id)

  async def load_share_register_data(_ctx: Any, as_of: str | None = None) -> Any:
    world.asked.append(as_of)
    return world.register()

  async def load_register_parties(_session: Any, _company_id: Any, party_ids: Sequence[str]) -> Any:
    return {party_id: party for party_id, party in world.parties().items() if party_id in party_ids}

  monkeypatch.setattr(share_register, "load_share_register_data", load_share_register_data)
  monkeypatch.setattr(people, "load_register_parties", load_register_parties)
  return world


@pytest_asyncio.fixture
async def year(world: World) -> World:
  """2026: a dividend paid, one only decided and one of the year before; 2025: Anna and Bo on the payroll."""
  split = ((world.anna, 600), (world.holding, 400))
  await world.dividend("paid", "2026-05-15", *split)
  await world.dividend("decided", "2026-06-15", *split)
  await world.dividend("paid", "2025-05-15", *split)
  await world.run("INSERT INTO ku31_filings (company_id, income_year, famansforetag) VALUES (:c, 2026, true)")
  await world.salary({await world.employee("Bo", "Ek"): 800_000, await world.employee("Anna ", "ek"): 700_000})
  return world


async def owner(world: World) -> dict[str, Any]:
  (found,) = (await load_k10_year(world.ctx, 2026))["owners"]
  assert isinstance(found, dict)
  return found


class TestLoadK10Year:
  async def test_computes_the_underlag_of_each_natural_person_owner_from_the_registers_the_dividends_and_the_payroll(self, year: World) -> None:
    view = await load_k10_year(year.ctx, 2026)
    assert data_response(view).status_code == 200
    assert year.asked == ["2025-12-31"]
    assert view["payroll"] == {"year": 2025, "total": 1_500_000, "runs": 1, "opening_balance_amount": 0, "employees": 2}
    assert (view["supported"], view["start_date"], view["total_shares_at_start"]) == (True, "2025-12-31", 1_000)
    assert view["famansforetag"] == {"value": True, "confirmed": True, "top_four_votes_pct": 100}
    assert view["company_holders"] == [{"party_id": year.holding, "name": "Holding AB", "shares": 400}]
    (anna,) = view["owners"]
    assert (anna["party_id"], anna["identity"], anna["shares_at_start"], anna["dividend_received"]) == (year.anna, "XXXXXXXX-1234", 600, 60_000)
    assert (anna["warnings"], anna["inputs_saved"]) == ([], False)
    # Bildande 25 000 kr for 1 000 shares, 600 of them kept.
    assert (anna["cost_basis"]["register_amount"], anna["cost_basis"]["complete"]) == (15_000, True)
    assert [e["amount"] for e in anna["own_pay_employees"]] == [700_000]
    # 0.6 x 322 400 + 50 % x (0.6 x 1 500 000 - 644 800) = 193 440 + 127 600.
    result = anna["result"]
    assert (result["basic_amount"], result["wage_space"], result["capital_interest"], result["annual_limit"]) == (193_440, 127_600, 0, 321_040)
    assert (result["dividend"], result["saved_space_carried_forward"]) == (60_000, 261_040)
    details = {line["key"]: line["detail_sv"] for line in result["lines"]}
    assert details["payroll_base"] == "Kontant bruttolön i 1 lönekörningar 2025 i Fortknox"
    assert details["own_pay"] == "Lön till Anna  ek 2025"
    assert details["cost_basis"] == "Aktieboken 15000 kr"
    assert details["dividend"] == "Bokförd utdelning med betalningsdag 2026"

  async def test_uses_what_the_owner_entered_over_the_books(self, year: World) -> None:
    sql = """INSERT INTO k10_owner_inputs (company_id, party_id, income_year, saved_dividend_space, cost_basis_override, own_pay_override)
      VALUES (:c, :p, 2026, 100000, 500000, 0)"""
    await year.run(sql, p=UUID(year.anna))
    anna = await owner(year)
    assert anna["inputs_saved"] is True
    # (500 000 - 100 000) x 11.55 % = 46 200; own pay 0 caps the lönebaserat utrymme at 0.
    result = anna["result"]
    assert (result["capital_interest"], result["wage_space"], result["total_limit"]) == (46_200, 0, 193_440 + 46_200 + 100_000)

  async def test_warns_when_the_owner_is_not_on_the_payroll_by_name_and_when_a_gift_leaves_the_cost_basis_open(self, world: World) -> None:
    await world.salary({await world.employee("Bo", "Ek"): 800_000})
    world.sale = {"transfer_reason": "gava", "price_total": None}
    world.more_events = [world.event(3, "2025-02-01", "overlatelse", world.anna, world.anna, 1, 600, transfer_reason="arv")]
    warnings = {w["code"]: w["message_sv"] for w in (await owner(world))["warnings"]}
    assert sorted(warnings) == ["K10_COST_BASIS_INCOMPLETE", "K10_OWN_PAY_UNMATCHED"]
    assert "gåva, arv" in warnings["K10_COST_BASIS_INCOMPLETE"]
    assert "2025 har namnet Anna Ek." in warnings["K10_OWN_PAY_UNMATCHED"]

  async def test_has_no_underlag_before_the_2026_rules(self, world: World) -> None:
    view = await load_k10_year(world.ctx, 2025)
    assert (view["supported"], view["owners"], view["parameters"]) == (False, [], None)
    assert "2026" in view["unsupported_reason_sv"]

  async def test_a_dividend_on_shares_acquired_in_the_year_gives_no_gransbelopp_and_a_warning(self, world: World) -> None:
    await world.dividend("paid", "2026-05-15", (world.bo, 50))
    view = await load_k10_year(world.ctx, 2026)
    assert [o["name"] for o in view["owners"]] == ["Anna Ek", "Bo Ek"]
    bo = view["owners"][1]
    assert (bo["shares_at_start"], bo["identity"], bo["result"]["dividend_service"]) == (0, None, 5_000)
    assert [w["code"] for w in bo["warnings"]] == ["K10_NO_SHARES_AT_START"]
    # Nobody confirmed the fåmansföretag for the year: what the aktiebok suggests.
    assert view["famansforetag"] == {"value": True, "confirmed": False, "top_four_votes_pct": 100}


class TestSaveK10Inputs:
  async def test_refuses_a_year_without_parameters_and_a_party_that_is_no_owner(self, year: World) -> None:
    before = await save_k10_inputs(year.ctx, {"party_id": year.anna, "income_year": 2025, "saved_dividend_space": Decimal(1)}, dry_run=False)
    assert (before.ok, before.code) == (False, "K10_YEAR_UNSUPPORTED")
    stranger = await save_k10_inputs(year.ctx, {"party_id": year.bo, "income_year": 2026, "saved_dividend_space": Decimal(1)}, dry_run=False)
    assert (stranger.ok, stranger.code) == (False, "K10_OWNER_NOT_FOUND")
    assert await year.count("k10_owner_inputs") == 0

  async def test_previews_without_writing_then_upserts_keeping_omitted_fields(self, year: World) -> None:
    entered = {"party_id": year.anna, "income_year": 2026, "saved_dividend_space": Decimal(120_000)}
    preview = await save_k10_inputs(year.ctx, entered, dry_run=True)
    assert (preview.ok, preview.dry_run, preview.preview["party"]["name"]) == (True, True, "Anna Ek")
    assert (preview.preview["before"]["saved_dividend_space"], preview.preview["after"]["saved_dividend_space"]) == (0, 120_000)
    assert preview.preview["after"]["uses_basic_amount"] is True
    assert "updated_at" not in preview.preview["after"]
    assert await year.count("k10_owner_inputs") == 0

    saved = await save_k10_inputs(year.ctx, {**entered, "cost_basis_override": Decimal(30_000), "note": " Från K10 "}, dry_run=False)
    assert saved.ok
    row = (await year.session.execute(text("SELECT * FROM k10_owner_inputs WHERE company_id = :c"), {"c": year.ctx.company_id})).mappings().one()
    assert (str(row["party_id"]), row["income_year"], row["updated_by"]) == (year.anna, 2026, year.ctx.user_id)
    assert (row["saved_dividend_space"], row["cost_basis_override"], row["payroll_base_override"], row["own_pay_override"]) == (120_000, 30_000, None, None)
    assert (row["uses_basic_amount"], row["note"]) == (True, "Från K10")
    assert saved.data["result"]["total_limit"] == 321_040 + 120_000

    # A field not sent keeps its value; null clears an override.
    again = await save_k10_inputs(
      year.ctx, {"party_id": year.anna, "income_year": 2026, "cost_basis_override": None, "uses_basic_amount": False}, dry_run=False
    )
    inputs = again.data["inputs"]
    assert (inputs["saved_dividend_space"], inputs["cost_basis_override"], inputs["uses_basic_amount"], inputs["note"]) == (120_000, None, False, "Från K10")
    assert await year.count("k10_owner_inputs") == 1


class TestPayrollCashPay:
  async def test_counts_the_authorised_pay_of_the_year(self, world: World) -> None:
    anna, bo = await world.employee("Anna", "Ek"), await world.employee("Bo", "Ek")
    await world.salary({anna: Decimal("30000.50"), bo: 40_000})
    await world.salary({anna: Decimal("30000.55")}, payment_date=date(2025, 7, 25), status="approved")
    await world.salary({anna: 1}, payment_date=date(2025, 8, 25), status="review")
    await world.salary({anna: 2}, payment_date=date(2024, 12, 23))
    pay = await load_payroll_cash_pay(world.session, world.ctx.company_id, 2025)
    assert [(e["name"], e["amount"]) for e in pay["employees"]] == [("Anna Ek", Decimal("60001.05")), ("Bo Ek", 40_000)]
    assert (pay["total"], pay["runs"], pay["opening_balance_amount"]) == (Decimal("100001.05"), 2, 0)

  async def test_leaves_out_f_skatt_and_payslips_taken_out_of_the_agi_and_adds_the_opening_balances(self, world: World) -> None:
    anna, consultant = await world.employee("Anna", "Ek"), await world.employee("Eva", "Konsult", f_skatt_status="f_skatt")
    await world.salary({anna: 10_000, consultant: 90_000})
    await world.salary({anna: 5_000}, payment_date=date(2025, 7, 25), removed_from_agi=True)
    opening = {"company_id": world.ctx.company_id, "employee_id": anna, "cutover_date": date(2025, 6, 1), "ytd_gross": 150_000}
    await insert_row(world.session, "employee_opening_balances", opening)
    pay = await load_payroll_cash_pay(world.session, world.ctx.company_id, 2025)
    assert [(e["employee_id"], e["amount"]) for e in pay["employees"]] == [(str(anna), 160_000)]
    assert (pay["total"], pay["opening_balance_amount"]) == (160_000, 150_000)


class TestInsiders:
  async def test_reads_the_holders_the_board_and_the_vd_of_each_day_once(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    replayed: list[tuple[int, str | None]] = []

    def replay(events: Sequence[Any], as_of: str | None = None) -> Any:
      replayed.append((len(events), as_of))
      if as_of == "2019-01-01":
        raise ShareRegisterError("SHARE_REGISTER_NOT_HELD", "Aktierna innehas inte.")
      return {"ranges": []}

    pct = 33.335
    holders = [{"party_id": world.anna, "capital_pct": pct}]
    monkeypatch.setattr(register_state, "replay_share_register", replay)
    monkeypatch.setattr(register_state, "summarize_holdings", lambda _ranges, classes: {"holders": holders if len(classes) == 1 else []})
    event = """INSERT INTO share_register_events (company_id, event_date, kind, created_by, share_class_id, to_party_id, range_start, range_end)
      VALUES (:c, '2020-01-10', 'bildande', :u, :k, :p, 1, 1000)"""
    await world.run(event, u=world.ctx.user_id, k=UUID(world.class_id), p=UUID(world.anna))
    for party_id, role, start, end in ((world.anna, "styrelsesuppleant", "2020-01-10", "2025-12-31"), (world.bo, "vice_vd", "2026-01-01", None)):
      dates = {"f": date.fromisoformat(start), "t": date.fromisoformat(end) if end else None}
      insert = "INSERT INTO company_roles (company_id, party_id, role, valid_from, valid_to, source) VALUES (:c, :p, :r, :f, :t, 'person')"
      await world.run(insert, p=UUID(party_id), r=role, **dates)

    timeline = await insiders.load_insider_timeline(world.ctx)
    assert insiders.insider_facts(timeline, world.anna, ["2025-06-01", "2026-06-01"]) == {
      "holder_capital_pct": Decimal("33.34"),
      "is_board": True,
      "is_ceo": False,
    }
    assert insiders.insider_facts(timeline, world.bo, ["2025-06-01", "2026-06-01"]) == {"holder_capital_pct": None, "is_board": False, "is_ceo": True}
    assert insiders.insider_facts(timeline, world.anna, ["2026-06-01"])["is_board"] is False
    assert replayed == [(1, "2025-06-01"), (1, "2026-06-01")]
    # A history that does not replay holds nobody.
    assert insiders.insider_facts(timeline, world.anna, ["2019-01-01"])["holder_capital_pct"] is None


# -- The owner loan register and KU20 (corporate.api.04) --


@pytest.fixture
def insiders_of(monkeypatch: pytest.MonkeyPatch, world: World) -> Any:
  """The insiders the registers name, on every day; the clock and the party a name registers."""

  def answer(*, holders: dict[str, Decimal] | None = None, board: Sequence[str] = ()) -> None:
    snapshot = insiders.InsiderSnapshot(holders=holders or {}, board=frozenset(board), ceo=frozenset())
    answers(monkeypatch, insiders, "load_insider_timeline", lambda _day: snapshot)

  answers(monkeypatch, people, "ensure_register_party", world.bo)
  monkeypatch.setattr(loans, "today_iso_stockholm", lambda: "2026-10-29", raising=False)
  answer()
  return answer


def lent(world: World, **over: Any) -> dict[str, Any]:
  return {"party": {"party_id": world.anna}, "direction": "lends", "principal": Decimal(50_000), "start_date": "2026-03-01", **over}


@pytest.mark.needs_stub("api.corporate.owner_tax.loans.create_owner_loan")
class TestCreateOwnerLoan:
  async def test_a_loan_to_a_60_percent_holder_is_registered_with_a_laneforbud_warning_on_1685_by_default(self, world: World, insiders_of: Any) -> None:
    insiders_of(holders={world.anna: Decimal(60)})
    outcome = await loans.create_owner_loan(world.ctx, lent(world), dry_run=False)
    assert outcome.ok
    assert (outcome.data["account"], outcome.data["outstanding"], outcome.data["loan_ban"]["status"]) == ("1685", 50_000, "prohibited")
    assert [w["code"] for w in outcome.warnings] == ["LOAN_BAN_PROHIBITED"]
    row = (await world.session.execute(text("SELECT * FROM owner_loans WHERE company_id = :c"), {"c": world.ctx.company_id})).mappings().one()
    assert (str(row["id"]), str(row["party_id"]), row["created_by"]) == (outcome.data["owner_loan_id"], world.anna, world.ctx.user_id)
    assert (row["kind"], row["direction"], row["account"], row["status"], row["exception"]) == ("loan", "lends", "1685", "active", "none")

  async def test_a_loan_from_an_owner_is_outside_the_forbud_on_2893_by_default_the_dry_run_writes_nothing(self, world: World, insiders_of: Any) -> None:
    insiders_of(holders={world.anna: Decimal(60)})
    borrowed = lent(world, direction="borrows", principal=Decimal(200_000), interest_rate=Decimal(5))
    preview = await loans.create_owner_loan(world.ctx, borrowed, dry_run=True)
    assert (preview.ok, preview.dry_run) == (True, True)
    assert (preview.preview["account"], preview.preview["loan_ban"]["status"], preview.preview["warnings"]) == ("2893", "not_applicable", [])
    assert await world.count("owner_loans") == 0

  async def test_a_business_loan_to_a_board_member_is_cleared_and_goes_on_the_21_10_list(self, world: World, insiders_of: Any) -> None:
    insiders_of(board=[world.bo])
    business = lent(world, party={"party_id": world.bo}, principal=Decimal(10_000), exception="business_loan")
    ban = (await loans.create_owner_loan(world.ctx, business, dry_run=False)).data["loan_ban"]
    assert (ban["status"], ban["exception"], ban["special_list"]) == ("exception", "business_loan", True)

  async def test_refuses_an_account_on_the_wrong_side_a_related_person_without_the_insider_and_outstanding_above_principal(
    self, world: World, insiders_of: Any
  ) -> None:
    refusals = {
      "OWNER_LOAN_ACCOUNT_INVALID": lent(world, account="2893"),
      "OWNER_LOAN_RELATED_REQUIRED": lent(world, party={"party_id": world.bo}, relation="related_person"),
      "OWNER_LOAN_OUTSTANDING_INVALID": lent(world, direction="borrows", principal=Decimal(100), outstanding=Decimal(200)),
    }
    for code, input_ in refusals.items():
      assert (await loans.create_owner_loan(world.ctx, input_, dry_run=False)).code == code
    assert await world.count("owner_loans") == 0

  async def test_refuses_a_personnummer_as_an_org_number_it_is_entered_in_the_app_only(self, world: World, insiders_of: Any) -> None:
    named = lent(world, party={"name": "Bo Ek", "org_number": "19121212-1212"})
    assert (await loans.create_owner_loan(world.ctx, named, dry_run=True)).code == "BOLAGET_PERSONNUMMER_IN_APP_ONLY"


@pytest.mark.needs_stub("api.corporate.owner_tax.loans.update_owner_loan")
class TestUpdateOwnerLoan:
  async def test_answers_not_found_and_refuses_to_change_a_cancelled_loan(self, world: World, insiders_of: Any) -> None:
    missing = await loans.update_owner_loan(world.ctx, {"owner_loan_id": NO_FIGURES, "outstanding": Decimal(1)}, dry_run=False)
    assert missing.code == "OWNER_LOAN_NOT_FOUND"
    loan_id = await world.loan(world.anna)
    await world.run("UPDATE owner_loans SET status = 'cancelled' WHERE company_id = :c AND id = :l", l=UUID(loan_id))
    cancelled = await loans.update_owner_loan(world.ctx, {"owner_loan_id": loan_id, "outstanding": Decimal(1)}, dry_run=False)
    assert cancelled.code == "OWNER_LOAN_STATUS_INVALID"

  async def test_marks_a_loan_repaid_outstanding_0_and_the_day(self, world: World, insiders_of: Any) -> None:
    loan_id = await world.loan(world.anna)
    outcome = await loans.update_owner_loan(world.ctx, {"owner_loan_id": loan_id, "status": "repaid", "repaid_on": "2026-11-30"}, dry_run=False)
    assert (outcome.ok, outcome.data["status"], outcome.data["outstanding"]) == (True, "repaid", 0)
    row = (await world.session.execute(text("SELECT * FROM owner_loans WHERE company_id = :c"), {"c": world.ctx.company_id})).mappings().one()
    assert (row["status"], row["repaid_on"], row["outstanding"], row["account"], row["interest_rate"]) == ("repaid", date(2026, 11, 30), 0, "2893", 5)


@pytest.mark.needs_stub("api.corporate.owner_tax.loans.set_loan_interest")
class TestSetLoanInterest:
  @pytest_asyncio.fixture
  async def loan_id(self, year: World, insiders_of: Any) -> str:
    return await year.loan(year.anna)

  async def test_warns_when_a_famansforetag_withheld_less_than_30_percent_on_interest_to_a_delagare(self, year: World, loan_id: str) -> None:
    paid = {"owner_loan_id": loan_id, "income_year": 2026, "interest_amount": Decimal(8_000), "tax_withheld": Decimal(0)}
    outcome = await loans.set_loan_interest(year.ctx, paid, dry_run=False)
    assert outcome.ok
    assert [w["code"] for w in outcome.warnings] == ["KU20_WITHHOLDING_EXPECTED"]
    row = (await year.session.execute(text("SELECT * FROM owner_loan_interest WHERE company_id = :c"), {"c": year.ctx.company_id})).mappings().one()
    assert (str(row["owner_loan_id"]), row["income_year"], row["interest_amount"], row["tax_withheld"]) == (loan_id, 2026, 8_000, 0)
    assert row["updated_by"] == year.ctx.user_id

  async def test_takes_30_percent_withheld_without_a_warning_and_refuses_tax_above_the_interest(self, year: World, loan_id: str) -> None:
    paid = {"owner_loan_id": loan_id, "income_year": 2026, "interest_amount": Decimal(8_000), "tax_withheld": Decimal(2_400)}
    withheld = await loans.set_loan_interest(year.ctx, paid, dry_run=False)
    assert (withheld.ok, withheld.warnings) == (True, [])
    above = {**paid, "interest_amount": Decimal(100), "tax_withheld": Decimal(200)}
    assert (await loans.set_loan_interest(year.ctx, above, dry_run=False)).code == "VALIDATION_ERROR"


@pytest.mark.needs_stub("api.corporate.owner_tax.ku20.load_ku20_status")
class TestLoadKu20Status:
  async def test_lists_interest_paid_to_persons_with_fields_503_001_and_061_companies_get_none(
    self, year: World, insiders_of: Any, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    insiders_of(holders={year.anna: Decimal(60)})
    answers(monkeypatch, ku31, "company_identity", {"name": "Exempel AB", "org_number": "5560160680"})
    contact = "UPDATE ku31_filings SET contact_name = 'Anna Ek', contact_phone = '070', contact_email = 'a@b.se' WHERE company_id = :c"
    await year.run(contact)
    await year.interest(await year.loan(year.anna), "8000.75", 2_400)
    await year.interest(await year.loan(year.holding), "5000", 0)
    await year.interest(await year.loan(year.anna, direction="lends", account="1685"), "900", 0)
    status = await ku20.load_ku20_status(year.ctx, 2026)
    (anna,) = status["recipients"]
    assert (anna["party_id"], anna["interest"], anna["reported_interest"], anna["reported_tax"]) == (year.anna, Decimal("8000.75"), 8_000, 2_400)
    assert (anna["delagare"], anna["expected_tax"], anna["reason"]) == (True, Decimal("2400.23"), None)
    assert (status["legal_person_interest"], status["blockers"], status["ready"]) == (5_000, [], True)
    assert [w["code"] for w in status["warnings"]] == ["KU20_WITHHOLDING_EXPECTED"]
