"""Port of src/lib/bokslut/pagaende-arbeten/__tests__/register.test.ts: the settings, the uppdrag and the year of the pågående
arbeten against Postgres, its triggers and the real engine. The TS queued the answers of every read; reports' momsdeklaration and
trial balance are still faked."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import posting_port
from api.bookkeeping.rows import pg_value
from api.bookkeeping.service import ContractRevenueRefusedError
from api.closing import contract_revenue, contract_revenue_posting, contract_revenue_repository
from api.closing.contract_revenue import ContractRevenueError, ContractSchema, contract_input
from api.common.zod import parse
from api.reports import vat_revenue_accounts
from api.tests.bookkeeping.engine_api05 import insert_accounts
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.closing.ledger_balances import fake_trial_balance
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, scalar, seed_company
from api.tests.integrity.test_pg_contract_revenue import elect_k3, insert_account
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

D = Decimal
SETTINGS = {"method": "successiv", "revenue_account": "3090"}


class Company:
  """A K3 company with the class 3 account 3090, not configured for moms."""

  def __init__(self, session: AsyncSession, seed: Seeded) -> None:
    self.session, self.seed, self.id = session, seed, seed.company_id
    self.period = str(seed.fiscal_period_id)

  async def save(self, account: str = "3090", method: str = "successiv") -> dict[str, Any]:
    return await contract_revenue.save_contract_revenue_settings(self.session, self.id, self.seed.user_id, {"method": method, "revenue_account": account})

  async def contract(self, **stated: Any) -> dict[str, Any]:
    figures = {
      "name": "Ombyggnad",
      "kind": "fast_pris",
      "figures_as_of": "2026-12-31",
      "contract_value": 1_000_000,
      "expected_total_cost": 800_000,
      "costs_to_date": 400_000,
      "billed_to_date": 300_000,
    }
    body = parse(ContractSchema, {**figures, **stated})
    return await contract_revenue.create_contract(self.session, self.id, self.seed.user_id, contract_input(body))

  async def book(self) -> dict[str, Any]:
    return await contract_revenue.book_contract_revenue_year(self.session, self.id, self.seed.user_id, self.period)

  async def preview(self) -> dict[str, Any]:
    return await contract_revenue.preview_contract_revenue_year(self.session, self.id, self.period)

  async def rate(self, account: str = "3090") -> Decimal | None:
    return await scalar(self.session, "SELECT default_vat_rate FROM chart_of_accounts WHERE company_id = :c AND account_number = :a", c=self.id, a=account)

  async def entries(self) -> int:
    return int(await scalar(self.session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=self.id))

  async def report_under_k2(self) -> None:
    statement = text("UPDATE fiscal_period_frameworks SET framework = 'k2' WHERE fiscal_period_id = :p")
    await self.session.execute(statement, {"p": self.seed.fiscal_period_id})

  async def post_by_hand(self, account: str, amount: int = 1000) -> None:
    lines = (Line("1930", debit_amount=amount), Line(account, credit_amount=amount))
    await insert_posted_journal_entry(self.session, self.seed, voucher_number=900, lines=lines)


async def refusal(awaitable: Any) -> tuple[str, dict[str, Any] | None]:
  with pytest.raises(ContractRevenueError) as refused:
    await awaitable
  return refused.value.code, refused.value.details


@pytest_asyncio.fixture
async def company(session: AsyncSession, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Company:
  fake_engine_owner_stubs(monkeypatch)
  fake_trial_balance(monkeypatch)

  async def no_accounts_of_its_own(*_: Any) -> dict[str, Any]:
    return {"explicitAccounts": set(), "mappingByAccount": {}}

  monkeypatch.setattr(vat_revenue_accounts, "fetch_dynamic_vat_accounts", no_accounts_of_its_own)
  if request.node.get_closest_marker("needs_stub") is None:
    monkeypatch.setattr(vat_revenue_accounts, "resolve_revenue_declaration_box", lambda _: None)
  seed = await seed_company(session)
  await elect_k3(session, seed.company_id, seed.fiscal_period_id)
  await insert_accounts(session, seed.company_id, seed.user_id, "1471", "1620", "2290", "2431", "2450", "4970", "6330")
  await insert_account(session, seed, "3090")
  return Company(session, seed)


@pytest_asyncio.fixture
async def configured(company: Company) -> Company:
  await company.save()
  return company


class TestSaveContractRevenueSettings:
  async def test_refuses_an_account_missing_from_the_chart(self, company: Company) -> None:
    assert await refusal(company.save("3099")) == ("CONTRACT_REVENUE_ACCOUNT_MISSING", {"account": "3099"})

  @pytest.mark.parametrize(
    ("account", "configured"),
    [
      ("3211", {}),
      ("3090", {"default_vat_treatment": "exempt"}),
      ("3090", {"default_vat_rate": D("0.25")}),
      pytest.param("3001", {}, marks=pytest.mark.needs_stub("api.reports.vat_revenue_accounts.resolve_revenue_declaration_box")),
      pytest.param(
        "3011", {"account_name": "Försäljning 25 % moms"}, marks=pytest.mark.needs_stub("api.reports.vat_revenue_accounts.resolve_revenue_declaration_box")
      ),
    ],
    ids=["never in ruta 05", "momskod", "momssats", "fixed map", "inference"],
  )
  async def test_refuses_an_account_a_momsruta_reads(self, company: Company, account: str, configured: Mapping[str, Any]) -> None:
    await insert_account(company.session, company.seed, account)
    for column, value in configured.items():
      await company.session.execute(
        text(f"UPDATE chart_of_accounts SET {column} = :value WHERE company_id = :c AND account_number = :a"), {"value": value, "c": company.id, "a": account}
      )
    before = await company.rate(account)
    assert await refusal(company.save(account)) == ("CONTRACT_REVENUE_ACCOUNT_VAT", {"account": account})
    assert await contract_revenue.get_contract_revenue_settings(company.session, company.id) is None
    assert await company.rate(account) == before

  async def test_refuses_an_account_with_posted_lines_outside_the_register_before_pinning_it(self, company: Company) -> None:
    await company.post_by_hand("3090")
    assert await refusal(company.save()) == ("CONTRACT_REVENUE_ACCOUNT_IN_USE", {"account": "3090"})
    assert await company.rate() is None
    assert await contract_revenue.get_contract_revenue_settings(company.session, company.id) is None

  async def test_keeps_the_account_the_settings_already_name_whatever_else_it_carries(self, configured: Company) -> None:
    await configured.post_by_hand("3090")
    assert await configured.save(method="fardigstallande") == {"method": "fardigstallande", "revenue_account": "3090"}

  async def test_answers_the_databases_refusal_of_an_account_in_use_as_the_same_error(self, company: Company, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unseen(*_: Any) -> bool:
      return False

    await company.post_by_hand("3090")
    monkeypatch.setattr(contract_revenue_repository, "account_in_use", unseen)
    assert await refusal(company.save()) == ("CONTRACT_REVENUE_ACCOUNT_IN_USE", {"account": "3090"})
    assert await company.rate() is None

  async def test_pins_an_unconfigured_account_at_momssats_0_then_saves_the_choice(self, company: Company) -> None:
    assert await company.save() == SETTINGS
    assert await company.rate() == 0
    assert await contract_revenue.get_contract_revenue_settings(company.session, company.id) == SETTINGS
    assert await scalar(company.session, "SELECT user_id FROM contract_revenue_settings WHERE company_id = :c", c=company.id) == company.seed.user_id

  async def test_keeps_an_account_already_at_momssats_0_as_it_is(self, company: Company, monkeypatch: pytest.MonkeyPatch) -> None:
    async def pinned_again(*_: Any) -> None:
      raise AssertionError("the account was already pinned")

    await insert_account(company.session, company.seed, "3095", 0)
    monkeypatch.setattr(contract_revenue_repository, "pin_outside_vat", pinned_again)
    assert await company.save("3095") == {**SETTINGS, "revenue_account": "3095"}


class TestDeleteContractRevenueSettings:
  async def test_removes_the_method_and_account(self, configured: Company) -> None:
    await configured.contract()
    await contract_revenue.delete_contract_revenue_settings(configured.session, configured.id)
    assert await contract_revenue.get_contract_revenue_settings(configured.session, configured.id) is None
    assert len(await contract_revenue.list_contracts(configured.session, configured.id)) == 1

  async def test_answers_not_configured_when_there_is_nothing_to_remove(self, company: Company) -> None:
    assert await refusal(contract_revenue.delete_contract_revenue_settings(company.session, company.id)) == ("CONTRACT_REVENUE_NOT_CONFIGURED", None)


class TestContracts:
  """Added in the port."""

  async def test_states_changes_and_deletes_an_uppdrag(self, company: Company) -> None:
    session, id_ = company.session, company.id
    created = await company.contract(grade_method="fysisk", stated_grade=0.3333)
    assert (created["company_id"], created["contract_value"], created["stated_grade"]) == (str(id_), 1_000_000, D("0.3333"))
    assert (created["figures_as_of"], created["reliable_outcome"], created["value_worked"]) == ("2026-12-31", True, None)
    body = contract_input(parse(ContractSchema, {**pg_value(contract_figures(created)), "name": " Tak ", "costs_to_date": 450_000.55}))
    updated = await contract_revenue.update_contract(session, id_, created["id"], body)
    assert updated == {**created, "name": "Tak", "costs_to_date": D("450000.55")}
    assert await contract_revenue.list_contracts(session, id_) == [updated]
    await contract_revenue.delete_contract(session, id_, created["id"])
    assert await contract_revenue.list_contracts(session, id_) == []

  async def test_knows_no_other_companys_uppdrag(self, company: Company) -> None:
    created = await company.contract()
    other: UUID = (await seed_company(company.session)).company_id
    body = contract_input(parse(ContractSchema, pg_value(contract_figures(created))))
    for company_id, contract_id in ((other, created["id"]), (company.id, str(uuid4())), (company.id, "c1")):
      assert await refusal(contract_revenue.update_contract(company.session, company_id, contract_id, body)) == ("CONTRACT_REVENUE_NOT_FOUND", None)
      assert await refusal(contract_revenue.delete_contract(company.session, company_id, contract_id)) == ("CONTRACT_REVENUE_NOT_FOUND", None)
    assert await contract_revenue.list_contracts(company.session, other) == []
    assert await contract_revenue.list_contracts(company.session, company.id) == [created]


def contract_figures(row: Mapping[str, Any]) -> dict[str, Any]:
  return {name: value for name, value in row.items() if name not in ("id", "company_id", "created_at")}


class TestBookContractRevenueYear:
  async def test_is_refused_before_a_method_and_account_are_chosen(self, company: Company) -> None:
    assert await refusal(company.book()) == ("CONTRACT_REVENUE_NOT_CONFIGURED", None)

  async def test_is_refused_for_a_financial_year_outside_the_company(self, configured: Company) -> None:
    other = await seed_company(configured.session)
    configured.period = str(other.fiscal_period_id)
    assert await refusal(configured.book()) == ("CONTRACT_REVENUE_NO_PERIOD", None)

  async def test_refuses_a_year_not_reported_under_k3_and_drafts_nothing(self, configured: Company) -> None:
    await configured.contract()
    await configured.report_under_k2()
    assert await refusal(configured.book()) == ("CONTRACT_REVENUE_NOT_K3", {"framework": "k2"})
    assert await configured.entries() == 0

  async def test_refuses_figures_stated_for_another_day_than_balansdagen(self, configured: Company) -> None:
    await configured.contract(figures_as_of="2025-12-31")
    assert await refusal(configured.book()) == ("CONTRACT_REVENUE_FIGURES_DATE", {"balansdag": "2026-12-31", "contracts": ["Ombyggnad"]})
    assert await configured.entries() == 0

  async def test_refuses_an_uppdrag_with_an_open_issue_and_books_nothing(self, configured: Company) -> None:
    # The TS stated a surveyed grade without its value, which the table's own CHECK refuses.
    await configured.contract(expected_total_cost=300_000)
    issues = {"issues": [{"code": "CONTRACT_ESTIMATE_BELOW_INCURRED", "contract": "Ombyggnad"}]}
    assert await refusal(configured.book()) == ("CONTRACT_REVENUE_INCOMPLETE", issues)
    assert await configured.entries() == 0

  @pytest.mark.parametrize(
    ("reason", "code"),
    [("stale", "CONTRACT_REVENUE_STALE"), ("not_k3", "CONTRACT_REVENUE_NOT_K3"), ("later_year", "CONTRACT_REVENUE_LATER_YEAR_BOOKED")],
  )
  async def test_answers_the_databases_refusals(self, configured: Company, monkeypatch: pytest.MonkeyPatch, reason: Any, code: str) -> None:
    async def refused(*_: Any, **__: Any) -> None:
      raise ContractRevenueRefusedError(reason)

    await configured.contract()
    monkeypatch.setattr(posting_port, "commit_sql_posting", refused)
    assert await refusal(configured.book()) == (code, None)

  async def test_answers_an_account_a_ruta_came_to_read(self, configured: Company, monkeypatch: pytest.MonkeyPatch) -> None:
    """Added in the port."""

    async def refused(*_: Any) -> None:
      raise contract_revenue_posting.ContractRevenueAccountError("3090", "vat_ruta")

    monkeypatch.setattr(contract_revenue_posting, "assert_revenue_adjustment_account", refused)
    assert await refusal(configured.book()) == ("CONTRACT_REVENUE_ACCOUNT_VAT", {"account": "3090"})

  async def test_books_the_change_on_balansdagen_against_the_pinned_account(self, configured: Company) -> None:
    await configured.contract()
    booked = await configured.book()
    # 400 000 of 800 000 done: half of 1 000 000 earned, 300 000 invoiced.
    [position] = booked["result"].positions
    assert (position.upparbetad_intakt, position.netto) == (500_000, 200_000)
    entry = pg_value(booked["entry"])
    assert (entry["entry_date"], entry["source_type"], entry["fiscal_period_id"], entry["status"]) == ("2026-12-31", "year_end", configured.period, "posted")
    assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in entry["lines"]] == [("1620", 200_000, 0), ("3090", 0, 200_000)]
    # Booking the same year again books only what changed: nothing.
    assert (await configured.book())["entry"] is None


class TestPreviewContractRevenueYear:
  async def test_shows_the_positions_the_lines_and_the_uppdrag_stated_for_another_day_without_booking(self, configured: Company) -> None:
    await configured.contract()
    await configured.contract(name="Tak", figures_as_of="2025-12-31")
    preview = await configured.preview()
    assert (preview["method"], preview["balansdag"], preview["framework"], preview["revenue_account"]) == ("successiv", "2026-12-31", "k3", "3090")
    assert len(preview["positions"]) == 2
    assert preview["stated_on_other_day"] == ["Tak"]
    assert preview["issues"] == []
    assert await configured.entries() == 0

  async def test_shows_the_years_framework_and_what_the_accounts_hold_beyond_the_register(self, configured: Company) -> None:
    contract = await configured.contract(costs_to_date=320_000)
    await configured.book()
    lines = (Line("1620", debit_amount=30_000), Line("2290", credit_amount=25_000), Line("1930", credit_amount=5_000))
    await insert_posted_journal_entry(configured.session, configured.seed, voucher_number=900, lines=lines)
    restated = contract_input(parse(ContractSchema, {**pg_value(contract_figures(contract)), "costs_to_date": 400_000}))
    await contract_revenue.update_contract(configured.session, configured.id, contract["id"], restated)
    await configured.report_under_k2()
    preview = await configured.preview()
    assert preview["framework"] == "k2"
    assert preview["unregistered"] == [{"account": "1620", "amount": 30_000}, {"account": "2290", "amount": -25_000}]
    # Only the register's own 100 000 is the base: the adjustment books 100 000 more.
    assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in preview["lines"]] == [
      ("1620", 100_000, 0),
      ("3090", 0, 100_000),
    ]
