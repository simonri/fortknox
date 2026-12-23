"""The unexplained checks' company, as rows (src/lib/unexplained/__tests__/fixtures.ts over
src/lib/measures/__tests__/fixtures.ts).

The TS builders make an in-memory company; the recorded parity fixture (record_reconciliation_unexplained.py) holds what
they built for each scenario, with what the reports the checks read answered on it. `insert_world` writes such a company
to the database under the fixture's own ids, and `answer_reports` hands the checks the recorded report answers while
reports' chunks have not ported them.

The base state is ok for every check that can run, except receivables_vs_ledger (invoice 1002, 3 000 open, has no
verifikat) and vat_declared_not_settled (Q2 2026 is declared but not settled).
"""

import json
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pytest
from api.reconciliation.unexplained.types import CheckContext
from api.reports import general_ledger, ledgers, vat_settlement, vat_settlement_match
from api.reports import service as reports
from api.skatteverket import service as skatteverket
from api.tests.fixtures.pg import commit_checks, insert_company_member, insert_user
from api.tests.parity.conftest import load_parity
from api.vat import service as vat
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

CO = "c0ffee00-0000-4000-8000-000000000001"
FP = "f0000000-0000-4000-8000-000000002026"
TODAY = "2026-10-16"
CA_1930 = "ca000000-0000-4000-8000-000000000001"
CA_1940 = "ca000000-0000-4000-8000-000000000002"

SCENARIOS: dict[str, dict[str, Any]] = {case.args[0]: case.result for case in load_parity("reconciliation/unexplained_checks.expected.json.gz").cases}


def _date(value: str | None) -> date | None:
  return date.fromisoformat(value) if value else None


async def _run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def _entry(session: AsyncSession, user_id: Any, entry: Mapping[str, Any]) -> None:
  await _run(
    session,
    """
    INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description,
                                 source_type, status, reverses_id, correction_of_id)
    VALUES (:id, :u, :c, :fp, :number, :series, :on, :description, :source, 'draft', :reverses, :corrects)
    """,
    id=entry["id"],
    u=user_id,
    c=CO,
    fp=entry["fiscal_period_id"],
    number=entry["voucher_number"],
    series=entry.get("voucher_series") or "A",
    on=_date(entry["entry_date"]),
    description=entry["description"],
    # A bank_transaction verifikat would need its bank row's booking context, which no check reads.
    source="manual" if entry["source_type"] == "bank_transaction" else entry["source_type"],
    reverses=entry.get("reverses_id"),
    corrects=entry.get("correction_of_id"),
  )
  for i, line in enumerate(entry["lines"]):
    await _run(
      session,
      "INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, sort_order) VALUES (:e, :a, :d, :k, :i)",
      e=entry["id"],
      a=line["account_number"],
      d=Decimal(line.get("debit") or 0),
      k=Decimal(line.get("credit") or 0),
      i=i,
    )
  if entry.get("status") != "draft":
    await _run(session, "UPDATE journal_entries SET status = 'posted' WHERE id = :id", id=entry["id"])
    await commit_checks(session)
    if entry["source_type"] == "storno":
      await _run(session, "UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :o", s=entry["id"], o=entry["reverses_id"])


async def _registers(session: AsyncSession, user_id: Any, data: Mapping[str, Any]) -> None:
  for customer in {i["customer_id"]: i["customer"] for i in data["invoices"]}.values():
    await _run(
      session,
      "INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, :name, 'swedish_business')",
      **customer,
      u=user_id,
      c=CO,
    )
  for i in data["invoices"]:
    await _run(
      session,
      """
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, currency, subtotal, vat_amount, total,
                            vat_treatment, vat_rate, status, paid_amount, remaining_amount, journal_entry_id)
      VALUES (:id, :u, :c, :customer, :number, :on, :due, :currency, :total, 0, :total, 'standard_25', 25, :status, :paid, :remaining, :entry)
      """,
      id=i["id"],
      u=user_id,
      c=CO,
      customer=i["customer_id"],
      number=i["invoice_number"],
      on=_date(i["invoice_date"]),
      due=_date(i["due_date"]),
      currency=i["currency"],
      total=i["total"],
      status=i["status"],
      paid=i["paid_amount"],
      remaining=i["total"] - i["paid_amount"],
      entry=i.get("journal_entry_id"),
    )
  for supplier in {i["supplier_id"]: i["supplier"] for i in data["supplierInvoices"]}.values():
    await _run(
      session,
      """
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, :name, 'swedish_business', 'SE', 30, 'SEK')
      """,
      **supplier,
      u=user_id,
      c=CO,
    )
  for i in data["supplierInvoices"]:
    await _run(
      session,
      """
      INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
                                     received_date, status, currency, subtotal, vat_amount, total, paid_amount, remaining_amount,
                                     vat_treatment, reverse_charge, is_credit_note, registration_journal_entry_id)
      VALUES (:id, :u, :c, :supplier, :arrival, :number, :on, :due, :on, :status, :currency, :total, 0, :total, :paid, :remaining,
              'standard_25', false, false, :entry)
      """,
      id=i["id"],
      u=user_id,
      c=CO,
      supplier=i["supplier_id"],
      arrival=i["arrival_number"],
      number=i["supplier_invoice_number"],
      on=_date(i["invoice_date"]),
      due=_date(i["due_date"]),
      status=i["status"],
      currency=i["currency"],
      total=i["total"],
      paid=i["total"] - i["remaining_amount"],
      remaining=i["remaining_amount"],
      entry=i.get("registration_journal_entry_id"),
    )


async def _bank_and_skattekonto(session: AsyncSession, user_id: Any, data: Mapping[str, Any]) -> None:
  tables = data["extraTables"]
  if len({a["ledger_account"] for a in data["cashAccounts"]}) < len(data["cashAccounts"]):
    # The database gives each cash account its own ledger account; the refusal for a shared one stays Accounted's.
    await _run(session, "ALTER TABLE cash_accounts DROP CONSTRAINT cash_accounts_company_id_ledger_account_key")
  for a in data["cashAccounts"]:
    await _run(
      session,
      """
      INSERT INTO cash_accounts (id, company_id, name, ledger_account, currency, iban, enabled, source, balance, balance_updated_at, balance_reference)
      VALUES (:id, :c, :name, :account, :currency, :iban, :enabled, 'manual', :balance, :at, CAST(:reference AS jsonb))
      """,
      id=a["id"],
      c=CO,
      name=a["name"],
      account=a["ledger_account"],
      currency=a["currency"],
      iban=a["iban"],
      enabled=a["enabled"],
      balance=a["balance"],
      at=datetime.fromisoformat(a["balance_updated_at"]) if a["balance_updated_at"] else None,
      reference=json.dumps(a["balance_reference"]) if a.get("balance_reference") else None,
    )
  for t in tables["transactions"]:
    await _run(
      session,
      """
      INSERT INTO transactions (id, company_id, user_id, cash_account_id, date, description, amount, currency, is_ignored, is_business, category)
      VALUES (:id, :c, :u, :cash, :on, :description, :amount, :currency, :ignored, :business, 'uncategorized')
      """,
      id=t["id"],
      c=CO,
      u=user_id,
      cash=t["cash_account_id"],
      on=_date(t["date"]),
      description=t["description"] or "",
      amount=t["amount"],
      currency=t["currency"],
      ignored=t["is_ignored"],
      business=t["is_business"],
    )
  for r in tables["skattekonto_transactions"]:
    await _run(
      session,
      """
      INSERT INTO skattekonto_transactions (id, company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status,
                                            journal_entry_id, is_ignored)
      VALUES (CAST(:id AS uuid), :c, CAST(:id AS text), :on, :label, :amount, :status, :entry, :ignored)
      """,
      id=r["id"],
      c=CO,
      on=_date(r["transaktionsdatum"]),
      label=r["transaktionstext"],
      amount=r["belopp_skatteverket"],
      status=r["status"],
      entry=r["journal_entry_id"],
      ignored=r["is_ignored"],
    )
  for e in tables["extension_data"]:
    await _run(
      session,
      "INSERT INTO extension_data (company_id, user_id, extension_id, key, value) VALUES (:c, :u, :extension, :key, CAST(:value AS jsonb))",
      c=CO,
      u=user_id,
      extension=e["extension_id"],
      key=e["key"],
      value=json.dumps(e["value"], default=str),
    )


async def insert_world(session: AsyncSession, scenario: str = "base") -> CheckContext:
  """The scenario's company in the database, and the context a check reads it with."""
  data = SCENARIOS[scenario]["data"]
  user_id = await insert_user(session)
  await _run(session, "INSERT INTO companies (id, name, entity_type, created_by) VALUES (:id, 'Test AB', 'aktiebolag', :u)", id=CO, u=user_id)
  await insert_company_member(session, CO, user_id)  # type: ignore[arg-type]
  settings = data["extraTables"]["company_settings"][0]
  await _run(
    session,
    """
    INSERT INTO company_settings (user_id, company_id, entity_type, accounting_method, vat_registered) VALUES (:u, :c, 'aktiebolag', :method, :vat)
    ON CONFLICT (company_id) DO UPDATE SET accounting_method = EXCLUDED.accounting_method, vat_registered = EXCLUDED.vat_registered
    """,
    u=user_id,
    c=CO,
    method=settings["accounting_method"],
    vat=settings["vat_registered"],
  )
  for p in data["fiscalPeriods"]:
    await _run(
      session,
      "INSERT INTO fiscal_periods (id, user_id, company_id, name, period_start, period_end) VALUES (:id, :u, :c, :name, :start, :end)",
      id=p["id"],
      u=user_id,
      c=CO,
      name=p["name"],
      start=_date(p["period_start"]),
      end=_date(p["period_end"]),
    )
  # The import fixture names no SIE batch (the provenance guard is not under test).
  await _run(session, "ALTER TABLE journal_entries DISABLE TRIGGER guard_sie_entry_provenance")
  for entry in data["entries"]:
    await _entry(session, user_id, entry)
  await _run(session, "ALTER TABLE journal_entries ENABLE TRIGGER guard_sie_entry_provenance")
  await _registers(session, user_id, data)
  await _bank_and_skattekonto(session, user_id, data)
  return CheckContext(session, CO, TODAY)


def answer_reports(monkeypatch: pytest.MonkeyPatch, scenario: str = "base") -> None:
  """The reports the checks read, and skatteverket's connection state, answer what Accounted's did on this company."""
  answers = SCENARIOS[scenario]["reports"]
  tables = SCENARIOS[scenario]["data"]["extraTables"]

  async def trial_balance(_session: Any, _company: Any, _period: Any, *, closing_entry: str, to_date: str) -> Any:
    assert closing_entry == "include"
    return answers["trial_balances"][to_date]

  async def huvudbok(_session: Any, _company: Any, period_id: Any, account_from: str, account_to: str) -> Any:
    assert period_id == FP
    return answers[f"general_ledger_{account_from}_{account_to}"]

  def answering(key: str) -> Any:
    async def answer(*_args: Any, **_kwargs: Any) -> Any:
      return answers[key]

    return answer

  async def filings(_session: Any, _company: Any) -> Any:
    return answers["vat_filings"]

  async def proposal(_session: Any, _company: Any, period_type: str, year: int, period: int) -> Any:
    return answers["vat_proposals"][f"{period_type}:{year}:{period}"]

  async def settlements(_session: Any, _company: Any, from_: str, to: str) -> Any:
    return answers["settlements_dated"][f"{from_}..{to}"]

  async def connection(_session: Any, _company: Any) -> str:
    return "connected" if tables["skatteverket_tokens"] else "not_connected"

  async def no_storno_pairs(*_args: Any, **_kwargs: Any) -> list[tuple[str, str]]:
    return []

  monkeypatch.setattr(reports, "generate_ar_reconciliation", answering("ar_reconciliation"))
  monkeypatch.setattr(reports, "generate_supplier_reconciliation", answering("supplier_reconciliation"))
  monkeypatch.setattr(ledgers, "generate_ar_ledger", answering("ar_ledger"))
  monkeypatch.setattr(ledgers, "generate_supplier_ledger", answering("supplier_ledger"))
  monkeypatch.setattr(general_ledger, "generate_general_ledger", huvudbok)
  monkeypatch.setattr(reports, "generate_trial_balance", trial_balance)
  monkeypatch.setattr(vat, "list_vat_filings", filings)
  monkeypatch.setattr(vat_settlement, "build_vat_settlement_proposal", proposal)
  monkeypatch.setattr(vat_settlement_match, "settlements_dated", settlements)
  monkeypatch.setattr(skatteverket, "read_skatteverket_connection", connection)
  monkeypatch.setattr(skatteverket, "load_imported_storno_pairs", no_storno_pairs)
