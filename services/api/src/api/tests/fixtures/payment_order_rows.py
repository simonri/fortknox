"""Payment orders and their debits as rows in memory (src/lib/payments/orders/__tests__/fixtures.ts), for the pure matching."""

from typing import Any

COMPANY, ACCOUNT, ORDER, INVOICE = "company-arcim", "acct-arcim", "order-arcim", "inv-arcim"


def order(id_: str = ORDER, **overrides: Any) -> dict[str, Any]:
  """arcimOrder: executed (ACSC) at the bank, not yet matched."""
  return {
    "id": id_,
    "company_id": COMPANY,
    "purpose": "supplier_invoice",
    "supplier_invoice_id": INVOICE,
    "supplier_invoice_payment_id": None,
    "matched_transaction_id": None,
    "status": "executed",
    "provider_payment_id": "pay-arcim-1",
    "amount": 10,
    "currency": "SEK",
    "requested_execution_date": "2026-10-13",
    "cash_account_id": ACCOUNT,
    "end_to_end_id": "ACC00000000000000000000000000000001",
    "payee_bankgiro": "55778815",
    "payee_plusgiro": None,
    "payee_iban": None,
    "payee_account": None,
    "payee_name": "Exempel Systems AB",
    "reference": "001",
    "signed_at": "2026-10-12T15:05:00Z",
    **overrides,
  }


def debit(**overrides: Any) -> dict[str, Any]:
  """arcimDebit, as the matcher reads it: no end-to-end id, the bankgiro zero-padded in the text."""
  return {
    "amount": -10,
    "currency": "SEK",
    "date": "2026-10-13",
    "value_date": "2026-10-13",
    "cash_account_id": ACCOUNT,
    "description": "EXEMPEL SYSTEMS BG 0000055778815",
    "reference": "Bg-bet. via internet",
    "counterparty_iban": None,
    "counterparty_account": None,
    "end_to_end_id": None,
    **overrides,
  }


def tax_order(**overrides: Any) -> dict[str, Any]:
  """rcvdTaxOrder: the skattekonto order, the bank still at RCVD."""
  tax = {
    "purpose": "skattekonto",
    "supplier_invoice_id": None,
    "status": "awaiting_signature",
    "amount": 12345,
    "requested_execution_date": "2026-10-27",
    "payee_bankgiro": "50501055",
    "payee_name": "Skatteverket",
    "reference": "1655446688087",
    "provider_payment_id": "pay-tax-1",
    "signed_at": None,
  }
  return order("order-tax", **{**tax, **overrides})


def tax_debit(**overrides: Any) -> dict[str, Any]:
  return debit(**{"amount": -12345, "date": "2026-10-27", "value_date": None, "description": "5050-1055 Betalning", "reference": None, **overrides})


def salary_order(id_: str, **overrides: Any) -> dict[str, Any]:
  """salaryOrder: one employee's net pay on a salary run."""
  salary = {
    "purpose": "salary",
    "supplier_invoice_id": None,
    "status": "accepted",
    "amount": 23456.5,
    "requested_execution_date": "2026-10-28",
    "payee_bankgiro": None,
    "payee_clearing": "8327",
    "payee_account": "9012345",
    "payee_name": "Anna Exempel",
    "reference": "Lön 2026-10",
    "end_to_end_id": f"ACC{id_:0<32}",
  }
  return order(id_, **{**salary, **overrides})


def salary_debit(**overrides: Any) -> dict[str, Any]:
  return debit(**{"amount": -23456.5, "date": "2026-10-28", "value_date": "2026-10-28", "description": "LÖN 2026-10", "reference": None, **overrides})
