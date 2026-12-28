"""Port of src/lib/bokslut/pagaende-arbeten/__tests__/posting.test.ts: the pågående-arbeten adjustment booked on balansdagen
through the real engine and register, and the note facts of what it booked. The TS mocked the posting port and the register's
balances."""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from api.bookkeeping import posting_port
from api.bookkeeping.rows import pg_value
from api.closing import contract_revenue_posting
from api.closing.contract_revenue_calculator import ContractInput, ContractRevenueAccounts, ContractRevenueResult
from api.closing.contract_revenue_disclosures import ContractRevenueDisclosures, GrossAmounts, InProgress, NettedGross, contract_revenue_disclosures
from api.closing.contract_revenue_posting import (
  ContractRevenueAccountError,
  book_contract_revenue_adjustment,
  contract_revenue_business_event,
  fetch_ledger_position_balances,
  unregistered_balances,
)
from api.reports import service as reports
from api.reports import vat_revenue_accounts
from api.tests.bookkeeping.engine_api05 import insert_accounts
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.closing.test_contract_revenue_calculator import contract
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, scalar
from api.tests.integrity.test_pg_contract_revenue import configured_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

D = Decimal
TAK = contract(innehallna_belopp=D(30_000))


class Company:
  """A K3 company with successiv vinstavräkning on 3095."""

  def __init__(self, session: AsyncSession, seed: Seeded) -> None:
    self.session, self.seed = session, seed

  async def book(self, *contracts: ContractInput, account: str = "3095", refuse_with_issues: bool = False) -> tuple[ContractRevenueResult, Any]:
    return await book_contract_revenue_adjustment(
      self.session,
      self.seed.company_id,
      self.seed.user_id,
      fiscal_period_id=str(self.seed.fiscal_period_id),
      period_end="2026-12-31",
      method="successiv",
      contracts=contracts or (TAK,),
      accounts=ContractRevenueAccounts(revenue_adjustment=account),
      refuse_with_issues=refuse_with_issues,
    )

  async def vouchers(self) -> int:
    return int(await scalar(self.session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=self.seed.company_id))


@pytest.fixture(autouse=True)
def vat_accounts(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  """The company's own momsruta per account, none."""
  own: dict[str, Any] = {"mappingByAccount": {}, "explicitAccounts": set()}

  async def fetch(*_: Any) -> dict[str, Any]:
    return own

  monkeypatch.setattr(vat_revenue_accounts, "fetch_dynamic_vat_accounts", fetch)
  return own


@pytest_asyncio.fixture
async def company(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Company:
  fake_engine_owner_stubs(monkeypatch)
  seed = await configured_company(session)
  await insert_accounts(session, seed.company_id, seed.user_id, "1471", "1620", "2290", "2431", "2450", "4970", "6330")
  return Company(session, seed)


def booked(lines: list[dict[str, Any]]) -> list[tuple[str, Decimal, Decimal]]:
  return [(line["account_number"], D(str(line["debit_amount"])), D(str(line["credit_amount"]))) for line in lines]


class TestBookContractRevenueAdjustment:
  async def test_refuses_a_revenue_account_the_momsdeklaration_reads_fixed_or_the_companys_own(self, company: Company, vat_accounts: dict[str, Any]) -> None:
    async def refusal(account: str) -> tuple[str, str, str]:
      with pytest.raises(ContractRevenueAccountError) as refused:
        await company.book(account=account)
      return refused.value.reason, refused.value.account, str(refused.value)

    assert await refusal("3001") == ("vat_ruta", "3001", "Konto 3001 ingår i momsdeklarationen och kan inte ta upparbetade intäkter")
    vat_accounts.update(mappingByAccount={"3095": {"box": "ruta05", "side": "credit"}}, explicitAccounts={"3095"})
    assert (await refusal("3095"))[0] == "vat_ruta"
    assert await refusal("1620") == ("not_revenue", "1620", "Konto 1620 är inte ett intäktskonto (kontoklass 3)")
    assert await company.vouchers() == 0
    # Added in the port: an account the company itself keeps out of the momsdeklaration is no longer read by the fixed map.
    vat_accounts.update(mappingByAccount={}, explicitAccounts={"3001"})
    await contract_revenue_posting.assert_revenue_adjustment_account(company.session, company.seed.company_id, "3001")

  async def test_drafts_the_year_end_adjustment_through_the_posting_port_on_balansdagen(self, company: Company, monkeypatch: pytest.MonkeyPatch) -> None:
    drafted: list[Mapping[str, Any]] = []
    draft_journal_entry = posting_port.draft_journal_entry

    async def spy(*args: Any, **kwargs: Any) -> Any:
      drafted.append(kwargs)
      return await draft_journal_entry(*args, **kwargs)

    monkeypatch.setattr(posting_port, "draft_journal_entry", spy)
    result, entry = await company.book()
    assert (pg_value(entry["entry_date"]), entry["source_type"], entry["status"]) == ("2026-12-31", "year_end", "posted")
    assert str(entry["fiscal_period_id"]) == str(company.seed.fiscal_period_id)
    assert entry["description"] == "Pågående arbeten enligt successiv vinstavräkning 2026-12-31"
    assert booked(entry["lines"]) == booked(result.lines) == [("1620", 200_000, 0), ("3095", 0, 200_000)]
    [call] = drafted
    # The engine takes the company's year_end series.
    assert "voucher_series" not in call["input_"]
    event = call["event"]()
    assert (event["kind"], event["occurredOn"], event["amount"]) == ("ledger.accrual", "2026-12-31", 200_000)
    assert event == contract_revenue_business_event(fiscal_period_id=str(company.seed.fiscal_period_id), period_end="2026-12-31", amount=D(200_000))
    assert event["mappingVersion"].startswith("se.contract-revenue")

  async def test_commits_the_draft_with_what_it_was_computed_from_in_one_sql_posting(self, company: Company) -> None:
    _, entry = await company.book()
    booking = (
      (
        await company.session.execute(
          text("SELECT method, accounts, contracts, positions, targets FROM contract_revenue_bookings WHERE journal_entry_id = CAST(:e AS uuid)"),
          {"e": str(entry["id"])},
        )
      )
      .mappings()
      .one()
    )
    assert dict(booking) == {
      "method": "successiv",
      "accounts": {
        "accruedRevenue": "1620",
        "billedInAdvance": "2450",
        "lossExpense": "6330",
        "lossProvision": "2290",
        "wipCosts": "1471",
        "wipCostsChange": "4970",
        "wipBilling": "2431",
        "revenueAdjustment": "3095",
      },
      "contracts": [
        {
          "id": "c1",
          "name": "Tak Storgatan 1",
          "kind": "fast_pris",
          "uppdragsinkomst": 1_000_000,
          "beraknade_totala_utgifter": 800_000,
          "nedlagda_utgifter": 400_000,
          "fakturerat": 300_000,
          "innehallna_belopp": 30_000,
          "tillforlitligt_utfall": True,
          "fardigstallandegrad_metod": "utgifter",
          "angiven_fardigstallandegrad": None,
          "ersattningsbara_utgifter": None,
          "upparbetat_lopande": None,
          "vasentligen_fullgjort": False,
        }
      ],
      "positions": [
        {
          "id": "c1",
          "name": "Tak Storgatan 1",
          "fardigstallandegrad_procent": 50,
          "upparbetad_intakt": 500_000,
          "netto": 200_000,
          "befarad_forlust": 0,
          "balanserade_utgifter": 0,
          "fakturerat_skuld": 0,
        }
      ],
      "targets": {"1620": 200_000, "2450": 0, "2290": 0, "1471": 0, "2431": 0},
    }

  async def test_books_nothing_when_the_registers_own_verifikat_already_hold_the_positions(self, company: Company) -> None:
    await company.book()
    result, entry = await company.book()
    assert (entry, result.lines) == (None, [])
    assert await company.vouchers() == 1

  async def test_books_only_the_change_from_what_the_register_holds_never_another_balance_on_the_account(self, company: Company) -> None:
    await insert_posted_journal_entry(
      company.session,
      company.seed,
      voucher_number=900,
      lines=(Line("1620", debit_amount=70_000), Line("1930", credit_amount=70_000)),
      entry_date=date(2026, 11, 1),
    )
    await company.book(contract(fakturerat=D(350_000)))
    result, entry = await company.book()
    assert booked(entry["lines"]) == booked(result.lines) == [("1620", 50_000, 0), ("3095", 0, 50_000)]

  async def test_books_nothing_while_a_contract_has_an_open_issue_when_asked_to_refuse(self, company: Company) -> None:
    """Added in the port."""
    unstated = contract(kind="lopande_rakning", fakturerat=D(0)), TAK
    result, entry = await company.book(*unstated, refuse_with_issues=True)
    assert (entry, len(result.issues), len(result.lines)) == (None, 1, 2)
    assert (await company.book(*unstated))[1] is not None

  async def test_fails_when_the_register_cannot_be_read_before_any_draft(self, company: Company, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(session: AsyncSession, *_: Any) -> Any:
      await session.execute(text("SELECT boom"))

    monkeypatch.setattr(contract_revenue_posting, "contract_revenue_register_balances", broken)
    with pytest.raises(RuntimeError, match="Kunde inte läsa registrets verifikationer: .*boom") as failed:
      await company.book()
    assert isinstance(failed.value.__cause__, DBAPIError)
    assert await company.vouchers() == 0


class TestUnregisteredBalances:
  async def test_names_what_the_position_accounts_hold_beyond_the_register_per_account(self, company: Company, monkeypatch: pytest.MonkeyPatch) -> None:
    accounts = ContractRevenueAccounts(revenue_adjustment="3095")
    asked: list[Any] = []

    async def trial_balance(_session: Any, _company_id: Any, fiscal_period_id: str, *, closing_entry: str) -> dict[str, Any]:
      asked.append((fiscal_period_id, closing_entry))
      held = {"1620": 250_000, "2290": -40_000, "2450": -10_000, "1930": 500_000}
      return {"rows": [{"account_number": a, "closing_debit": D(max(v, 0)), "closing_credit": D(max(-v, 0))} for a, v in held.items()]}

    monkeypatch.setattr(reports, "generate_trial_balance", trial_balance)
    ledger = await fetch_ledger_position_balances(company.session, company.seed.company_id, "period-1", accounts)
    assert (ledger, asked) == ({"1620": 250_000, "2290": -40_000, "2450": -10_000}, [("period-1", "include")])
    assert unregistered_balances(ledger, {"1620": D(200_000), "2450": D(-10_000)}, accounts) == [
      {"account": "1620", "amount": 50_000},
      {"account": "2290", "amount": -40_000},
    ]


class TestContractRevenueDisclosures:
  """K3 23.29-23.30."""

  async def test_states_the_principle_the_methods_and_the_amounts_in_progress(self, company: Company) -> None:
    result, _ = await company.book()
    assert contract_revenue_disclosures(result, [TAK]) == ContractRevenueDisclosures(
      principle="successiv",
      completion_methods=["utgifter"],
      in_progress=InProgress(upparbetade_intakter=D(500_000), fakturerade_belopp=D(300_000), innehallna_belopp=D(30_000)),
      netted_gross=NettedGross(assets=GrossAmounts(D(500_000), D(300_000)), liabilities=GrossAmounts(D(0), D(0))),
      befarade_forluster=D(0),
    )
