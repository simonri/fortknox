"""Company facts from the sources of record that need no document (port of src/lib/arkiv/facts/derive-company.ts): the ledger (what
was paid and earned, what stands on the balance sheet), the registers (employees, bank connections, the company settings)
and the Bolagsverket snapshot. The brain reads facts, not prose, and most companies have a ledger long before they upload an
agreement.

Every fact here is recomputed on each run and recorded through record_company_fact, which keeps the same value in place and
supersedes a changed one, so a nightly run leaves no churn. Baselines (typical monthly cost per account) are what an anomaly
is measured against. A fact a document or a person already established is left alone: the registry and the ledger rank below
them for the terms of the company."""

from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from decimal import Decimal
from statistics import median
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_balance import account_balance_through
from api.arkiv import repository
from api.arkiv.facts.store import RecordFactInput, list_live_facts, record_fact, revert_fact
from api.arkiv.graph.build import months_back_iso
from api.arkiv.graph.snapshot import get_company_graph, mark_company_graph_stale
from api.arkiv.numbers import now_iso, whole
from api.common.db_error import db_error
from api.documents.repository import Fetched
from api.money import round_ore

TOP_COUNTERPARTIES = 5
BASELINE_MIN_MONTHS = 3
REGISTRY_GUARDED = frozenset({"fiscal_year", "board"})
"""Written from the registry only when no document or person holds them."""
RETIRABLE = frozenset({"monthly_cost_baseline", "top_counterparty", "bank_connection"})
"""The many-valued predicates this derivation owns. A single-valued fact is superseded by record_company_fact when its value
changes; a many-valued one accumulates, so a baseline that moved or a counterparty that dropped out of the top five would
stay live next to its replacement unless retired here. Only ledger and registry facts are touched: a document's or a
person's fact under the same predicate is theirs."""


@dataclass(frozen=True, slots=True)
class LedgerLine:
  account_number: str
  entry_date: str
  debit: Decimal = Decimal(0)
  credit: Decimal = Decimal(0)


@dataclass(frozen=True, slots=True)
class LoanBalance:
  """What stands on a loan account today, credit minus debit, read as every balance is (account_balance_through): the latest
  ingående balans plus what is booked after it, never the sum of every posting."""

  account: str
  balance: Decimal


@dataclass(frozen=True, slots=True)
class Counterparty:
  """By money moved in the period, from the company graph; `ref` is the graph node the fact points back at."""

  name: str
  flow: Decimal
  ref: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class CompanyFactInputs:
  today: str
  lines: Sequence[LedgerLine] = ()
  """Posted lines of the last twelve months on the result accounts read here."""
  loan_balances: Sequence[LoanBalance] = ()
  account_name: Callable[[str], str | None] = lambda _account: None
  active_employees: int | None = None
  accounting_method: Literal["accrual", "cash"] | None = None
  fiscal_year_start_month: int | None = None
  tic: Mapping[str, Any] | None = None
  """companies.tic_snapshot: sniCodes, beneficialOwners, employeeRange."""
  bank_connections: Sequence[Mapping[str, Any]] = ()
  counterparties: Sequence[Counterparty] = ()
  held_by_higher_trust: AbstractSet[str] = frozenset()
  """Predicates a document or a person already holds a live fact for: the registry does not overwrite them."""


@dataclass(frozen=True, slots=True)
class CompanyFactDraft:
  predicate: str
  value: Any
  value_text: str
  source_kind: Literal["ledger", "registry"]
  evidence: dict[str, Any]
  single_valued: bool = True


class DeriveCompanyFactsOutcome(TypedDict):
  recorded: int
  retired: int
  """Many-valued facts of an earlier run that this run no longer derives, deprecated."""
  predicates: list[str]


def period_start(today: str) -> str:
  """Twelve months back from today, as YYYY-MM-DD."""
  return months_back_iso(today, 12)


def _kr(amount: Decimal | int) -> str:
  return f"{whole(amount)} kr"


def _by_month(lines: Sequence[LedgerLine]) -> dict[str, Decimal]:
  months: dict[str, Decimal] = {}
  for line in lines:
    month = line.entry_date[:7]
    months[month] = months.get(month, Decimal(0)) + line.debit
  return months


def _debits(lines: Sequence[LedgerLine], first: str, last: str) -> list[LedgerLine]:
  return [line for line in lines if first <= line.account_number <= last and line.debit > 0]


def _ledger_facts(inputs: CompanyFactInputs) -> list[CompanyFactDraft]:
  start = period_start(inputs.today)
  recent = [line for line in inputs.lines if start <= line.entry_date <= inputs.today]
  period = {"from": start, "to": inputs.today}
  drafts = []

  # Salaries: the months that had any, averaged. 7000-7399 is gross pay in BAS; the fees on 75xx are not pay.
  if salaries := _by_month(_debits(recent, "7000", "7399")):
    average = round_ore(sum(salaries.values()) / len(salaries))
    evidence = {"accounts": "7000-7399", "months": len(salaries), **period}
    drafts.append(CompanyFactDraft("monthly_salary_cost", average, f"{_kr(average)}/mån ({len(salaries)} mån med lön)", "ledger", evidence))

  # Revenue: the 3xxx accounts, net of credit notes.
  revenue = sum((line.credit - line.debit for line in recent if "3000" <= line.account_number <= "3799"), Decimal(0))
  if revenue != 0:
    drafts.append(CompanyFactDraft("revenue_12m", round_ore(revenue), f"{_kr(revenue)} (12 mån)", "ledger", {"accounts": "3000-3799", **period}))

  # Loans: what stands on the balance sheet today. 2310-2399 is every long-term loan in BAS (bonds and convertibles,
  # overdrafts, credit institutions, group and other loans); 2840-2849 the short-term ones.
  loans = sum((loan.balance for loan in inputs.loan_balances), Decimal(0))
  if abs(loans) >= 1:
    accounts = [{"account": loan.account, "balance": round_ore(loan.balance)} for loan in sorted(inputs.loan_balances, key=lambda loan: loan.account)]
    breakdown = "; ".join(f"{a['account']}: {_kr(a['balance'])}" for a in accounts) if len(accounts) > 1 else accounts[0]["account"]
    evidence = {"accounts": accounts, "as_of": inputs.today}
    drafts.append(CompanyFactDraft("loan_balance", round_ore(loans), f"{_kr(loans)} ({breakdown})", "ledger", evidence))

  # Baselines: the typical month per cost account with enough months to say so.
  costs: dict[str, list[LedgerLine]] = {}
  for line in _debits(recent, "4000", "7999"):
    costs.setdefault(line.account_number, []).append(line)
  for account in sorted(costs):
    months = _by_month(costs[account])
    if len(months) < BASELINE_MIN_MONTHS:
      continue
    mid, low, high = round_ore(median(months.values())), round_ore(min(months.values())), round_ore(max(months.values()))
    name = inputs.account_name(account)
    drafts.append(
      CompanyFactDraft(
        "monthly_cost_baseline",
        {"account": account, "name": name, "median": mid, "low": low, "high": high, "months": len(months)},
        f"{f'{account} {name}' if name else account}: typiskt {_kr(mid)}/mån ({_kr(low)} till {_kr(high)}, {len(months)} mån)",
        "ledger",
        {"account": account, "months": len(months), **period},
        single_valued=False,
      )
    )

  # Counterparties: who the money moves with, from the graph's flows.
  for c in sorted((c for c in inputs.counterparties if c.flow > 0), key=lambda c: c.flow, reverse=True)[:TOP_COUNTERPARTIES]:
    evidence = {**({"node": c.ref} if c.ref else {}), **period}
    value = {"name": c.name, "flow": round_ore(c.flow)}
    drafts.append(CompanyFactDraft("top_counterparty", value, f"{c.name}: {_kr(c.flow)} (12 mån)", "ledger", evidence, single_valued=False))
  return drafts


def _fiscal_year(start_month: int) -> str:
  end = (start_month + 10) % 12 + 1
  last_day = 28 if end == 2 else 30 if end in (4, 6, 9, 11) else 31
  return f"{start_month:02d}01 - {end:02d}{last_day}"


def _register_facts(inputs: CompanyFactInputs) -> list[CompanyFactDraft]:
  drafts = []
  if inputs.active_employees is not None:
    evidence = {"register": "employees", "as_of": inputs.today}
    text = f"{inputs.active_employees} aktiva anställda i lönesystemet"
    drafts.append(CompanyFactDraft("employee_count", inputs.active_employees, text, "registry", evidence))
  if inputs.accounting_method:
    cash = inputs.accounting_method == "cash"
    text = "Bokslutsmetoden (kontantmetoden), enligt inställningarna" if cash else "Faktureringsmetoden, enligt inställningarna"
    drafts.append(CompanyFactDraft("accounting_method", inputs.accounting_method, text, "registry", {"register": "company_settings"}))
  if inputs.fiscal_year_start_month:
    year = _fiscal_year(inputs.fiscal_year_start_month)
    drafts.append(CompanyFactDraft("fiscal_year", year, f"{year} (enligt inställningarna)", "registry", {"register": "company_settings"}))
  for bank in inputs.bank_connections:
    if name := bank["bank_name"]:
      since = bank["created_at"][:10]
      evidence = {"register": "bank_connections"}
      drafts.append(CompanyFactDraft("bank_connection", {"bank": name, "since": since}, f"{name}, ansluten {since}", "registry", evidence, single_valued=False))

  # The Bolagsverket snapshot: industry, owners, and what the registry says about employees (often stale, kept as what the
  # registry says).
  tic, bolagsverket = inputs.tic or {}, {"register": "bolagsverket"}
  sni = tic.get("sniCodes") or []
  if codes := [f"{c['code']}{f' {c["name"]}' if c.get('name') else ''}" for c in sni if c.get("code")]:
    drafts.append(CompanyFactDraft("sni_codes", [c.get("code") for c in sni], "; ".join(codes), "registry", bolagsverket))
  owners = [f"{o['name']}{f' ({o["extentDescription"]})' if o.get('extentDescription') else ''}" for o in tic.get("beneficialOwners") or [] if o.get("name")]
  if owners:
    drafts.append(CompanyFactDraft("beneficial_owners", owners, "; ".join(owners), "registry", bolagsverket))
  if employees := tic.get("employeeRange"):
    drafts.append(CompanyFactDraft("employee_range_registry", employees, f"{employees} (enligt registret)", "registry", bolagsverket))
  return [d for d in drafts if d.predicate not in REGISTRY_GUARDED & inputs.held_by_higher_trust]


def company_facts_from(inputs: CompanyFactInputs) -> list[CompanyFactDraft]:
  """The facts, pure: what the inputs say, nothing about the database."""
  return [*_ledger_facts(inputs), *_register_facts(inputs)]


def _rows(found: Fetched) -> list[dict[str, Any]]:
  if found.error is not None:
    raise db_error(found.error, "company facts input failed")
  return found.rows


def _first(found: Fetched) -> dict[str, Any]:
  return next(iter(_rows(found)), {})


async def _loan_balances(session: AsyncSession, company_id: str, today: str) -> list[LoanBalance]:
  """A loan's balance is its latest IB plus what came after: the sum of every posting counted the loan once more for each
  year-end. A balance that cannot be read stops the run instead of recording, or retiring, a loan fact on a guess."""
  loans = []
  for row in _rows(await repository.loan_accounts(session, company_id)):
    account = row["account_number"]
    debit_minus_credit = await account_balance_through(session, company_id, account, today)
    if debit_minus_credit is None:
      raise RuntimeError(f"company facts input failed: balance of {account}")
    if debit_minus_credit != 0:
      loans.append(LoanBalance(account, -debit_minus_credit))
  return loans


async def _counterparties(session: AsyncSession, company_id: str, today: str) -> list[Counterparty]:
  """The graph's flow counts both sides of every voucher (debits and credits); the money that moved is half of it."""
  graph = await get_company_graph(session, company_id, today=today)
  return [Counterparty(n["label"], Decimal(str(n["meta"].get("flow") or 0)) / 2, n["ref"]) for n in graph["nodes"] if n["kind"] in ("party", "merchant")]


async def derive_company_facts(
  session: AsyncSession, company_id: UUID | str, today: str, account_name: Callable[[str], str | None]
) -> DeriveCompanyFactsOutcome:
  """Loads the inputs for one company, computes the facts and records them."""
  company_id = str(company_id)
  lines = _rows(await repository.result_lines_since(session, company_id, period_start(today)))
  loans = await _loan_balances(session, company_id, today)
  employees = _first(await repository.active_employee_count(session, company_id))
  settings = _first(await repository.accounting_settings(session, company_id))
  registry = _first(await repository.registry_snapshot(session, company_id))
  banks = _rows(await repository.active_banks(session, company_id))
  held = await list_live_facts(session, company_id, "company", company_id)
  drafts = company_facts_from(
    CompanyFactInputs(
      today=today,
      lines=[LedgerLine(**line) for line in lines],
      loan_balances=loans,
      account_name=account_name,
      active_employees=employees["count"],
      accounting_method=settings.get("accounting_method"),
      fiscal_year_start_month=settings.get("fiscal_year_start_month"),
      tic=registry.get("tic_snapshot"),
      bank_connections=banks,
      counterparties=await _counterparties(session, company_id, today),
      held_by_higher_trust={f["predicate"] for f in held if f["source_kind"] in ("extraction", "person")},
    )
  )
  for draft in drafts:
    await record_fact(
      session,
      RecordFactInput(
        company_id=company_id,
        subject_kind="company",
        subject_id=company_id,
        predicate=draft.predicate,
        value=draft.value,
        value_text=draft.value_text,
        single_valued=draft.single_valued,
        source_kind=draft.source_kind,
        evidence={**draft.evidence, "at": now_iso(), "derived": "company"},
      ),
    )
  derived = {(d.predicate, d.value_text) for d in drafts}
  stale = [f for f in held if f["predicate"] in RETIRABLE and f["source_kind"] in ("ledger", "registry") and (f["predicate"], f["value_text"]) not in derived]
  for fact in stale:
    await revert_fact(session, fact["id"], "not derived by the latest run")
  # The facts are nodes of the graph: the next read draws them.
  if drafts or stale:
    await mark_company_graph_stale(session, company_id)
  return {"recorded": len(drafts), "retired": len(stale), "predicates": list(dict.fromkeys(d.predicate for d in drafts))}
