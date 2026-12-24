"""The paying account as the dashboard shows it beside a payment file (port of src/lib/salary/payment/payment-account.ts,
ported early by salary.api.11): the salary run's payment file panel, the tax payment panel and the "Konto för
löneutbetalningar" row under Inställningar → Löner (crm#1483). It is the resolution the files themselves run
(api.transactions.payments.paying_account), so what the page names is what the file pays from.

With a salary run, a booked run answers the account its salary verifikat credits; any other run, and no run at all,
answers the primary bank account, which the booking will credit and which the supplier and tax files pay from.
"""

from typing import Any

from api.cash_accounts.nordea import is_nordea_bic
from api.cash_accounts.swedbank import is_swedbank_bic
from api.common.db_error import db_error
from api.salary.payment.instruction_bank import salary_instruction_bank
from api.salary.posted_run_entries import booked_net_pay_account
from api.salary.rows import json_rows, select_rows
from api.transactions.payments.paying_account import paying_account_summary, resolve_paying_account
from sqlalchemy.ext.asyncio import AsyncSession


async def load_payment_file_account_view(session: AsyncSession, company_id: Any, log: Any, salary_run_id: str | None = None) -> dict[str, Any]:
  """`{"ok": True, "view": PaymentFileAccountView}` or `{"ok": False, "code": "SALARY_RUN_NOT_FOUND"}`. The view:

  - `account`: PayingAccountSummary;
  - `basis`: 'booked' is the account a booked run's salary verifikat credits, fixed by the verifikat; 'primary' the
    company's primary bank account, changed under Inställningar → Bokföring;
  - `missing`: what a pain.001 cannot be made without on the account ('iban' | 'bic'), or None when it can pay;
  - `instruction_bank`: the bank whose upload instructions open first (instruction_bank.py);
  - `swedbank`: the account's bank is Swedbank (a savings bank included): its files need Swedbank's SignerID and
    Corporate Pay id;
  - `nordea`: the account's bank is Nordea: its files need Nordea's Signer ID."""
  booked_ledger_account: str | None = None
  if salary_run_id:
    runs = await select_rows(session, "salary_runs", {"id": salary_run_id, "company_id": company_id}, columns="id, status, salary_entry_id")
    if runs.error is not None:
      raise db_error(runs.error)
    run = next(iter(json_rows(runs)), None)
    if run is None:
      return {"ok": False, "code": "SALARY_RUN_NOT_FOUND"}
    booked_ledger_account = await booked_net_pay_account(session, company_id, run)

  settings = await select_rows(session, "company_settings", {"company_id": company_id}, columns="iban, bic, salary_default_bank")
  if settings.error is not None:
    raise db_error(settings.error)
  stored = next(iter(json_rows(settings)), None)

  paying = await resolve_paying_account(session, company_id, log, settings=stored, booked_ledger_account=booked_ledger_account)
  account = paying["account"]
  return {
    "ok": True,
    "view": {
      "account": paying_account_summary(account),
      "basis": "booked" if booked_ledger_account else "primary",
      "missing": None if paying["ok"] else paying["missing"],
      "instruction_bank": salary_instruction_bank(account["iban"] if paying["ok"] else None, (stored or {}).get("salary_default_bank")),
      "swedbank": paying["ok"] and is_swedbank_bic(account["bic"]),
      "nordea": paying["ok"] and is_nordea_bic(account["bic"]),
    },
  }
