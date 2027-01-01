"""A company whose proposals are approved for real: `approve` stages one and runs commit_pending_operation on it."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from api.agent import repository, service
from api.bookkeeping import engine
from api.models.user import User
from api.reconciliation import db
from api.tests.agent.rows import insert_row, pending_operation, scalars
from api.tests.banking import match_fakes
from api.tests.fixtures.pg import Seeded, insert_document, insert_transaction
from api.tests.invoicing.conftest import upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

KEY = {"type": "api_key", "label": "Bookkeeping agent"}
PERSON = {"type": "user", "label": "anna@example.se"}


@dataclass
class Approved:
  """What an approval answered, and the operation as it left it."""

  id: str
  result: dict[str, Any]
  row: dict[str, Any]

  @property
  def data(self) -> Any:
    return self.result.get("data")

  @property
  def refusal(self) -> tuple[Any, Any, Any]:
    """(http_status, code, the operation's status)."""
    return self.result.get("http_status"), self.result.get("code"), self.row["status"]


@dataclass
class CommitWorld:
  session: AsyncSession
  tenant: Seeded
  user: User

  @property
  def company(self) -> UUID:
    return self.tenant.company_id

  async def stage(self, operation_type: str, params: dict[str, Any] | None = None, **row: Any) -> str:
    return await pending_operation(self.session, self.tenant, None, operation_type=operation_type, params=params or {}, **row)

  async def read(self, operation_id: str) -> dict[str, Any]:
    row = await repository.pending_operation(self.session, self.company, operation_id)
    assert row is not None
    return row

  async def commit(self, operation_id: str, operation: dict[str, Any] | None = None, **how: Any) -> Approved:
    """Approve it as `operation`, the row as the door first read it."""
    how = {"commit_method": "user_accept", "actor": PERSON, **how}
    result = await service.commit_pending_operation(self.session, self.tenant.user_id, self.company, operation or await self.read(operation_id), **how)
    return Approved(operation_id, result, await self.read(operation_id))

  async def approve(self, operation_type: str, params: dict[str, Any] | None = None, *, row: dict[str, Any] | None = None, **how: Any) -> Approved:
    return await self.commit(await self.stage(operation_type, params, **(row or {})), **how)

  async def done(self, operation_type: str, params: dict[str, Any] | None = None, **how: Any) -> Any:
    """Approve it; the executor's data once committed."""
    approved = await self.approve(operation_type, params, **how)
    assert approved.result["status"] == "committed", approved.result
    assert approved.row["status"] == "committed"
    return approved.data

  # Rows.

  async def settings(self, **values: Any) -> None:
    await upsert_settings(self.session, self.company, self.tenant.user_id, **values)

  async def chart(self, *numbers: str) -> None:
    for number in numbers:
      await self.session.execute(
        text("""INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance)
          VALUES (:u, :c, CAST(:n AS text), 'Konto ' || CAST(:n AS text), CAST(left(CAST(:n AS text), 1) AS int), left(CAST(:n AS text), 2), :type, :side)
          ON CONFLICT DO NOTHING"""),
        {
          "u": self.tenant.user_id,
          "c": self.company,
          "n": number,
          "type": {"1": "asset", "2": "liability", "3": "revenue"}.get(number[0], "expense"),
          "side": "credit" if number[0] in "23" else "debit",
        },
      )

  async def transaction(self, amount: Any = -100, day: date = date(2026, 6, 1), **columns: Any) -> str:
    """An open bank row; `columns` are what insert_transaction takes, or any other column."""
    own = {name: columns.pop(name) for name in ("description", "journal_entry_id", "cash_account_id") if name in columns}
    row = await insert_transaction(self.session, self.company, self.tenant.user_id, amount=Decimal(str(amount)), transaction_date=day, **own)
    for name, value in columns.items():
      await self.execute(f"UPDATE transactions SET {name} = :value WHERE id = :id", value=value, id=row)
    return str(row)

  async def customer(self, **columns: Any) -> str:
    return await insert_row(
      self.session,
      "customers",
      **{"company_id": self.company, "user_id": self.tenant.user_id, "name": "Kund AB", "customer_type": "swedish_business", **columns},
    )

  async def invoice(self, total: Any = 1250, **columns: Any) -> str:
    """A sent invoice with 25 % moms, and its one line."""
    total = Decimal(str(total))
    vat = (total / 5).quantize(Decimal("0.01"))
    values = {"subtotal": total - vat, "vat_amount": vat, "customer_id": await self.customer() if "customer_id" not in columns else None, **columns}
    invoice_id = await match_fakes.insert_invoice(self.session, self.company, self.tenant.user_id, total=total, **values)
    line = {"quantity": 1, "unit": "st", "unit_price": total - vat, "line_total": total - vat, "vat_rate": Decimal(25), "vat_amount": vat}
    await match_fakes.insert_items(self.session, invoice_id, [line])
    return str(invoice_id)

  async def supplier_invoice(self, total: Any = 1250, **columns: Any) -> str:
    """A registered supplier invoice with 25 % moms, and its one line on 5410."""
    total = Decimal(str(total))
    vat = (total / 5).quantize(Decimal("0.01"))
    values = {"subtotal": total - vat, "vat_amount": vat, **columns}
    invoice_id = await match_fakes.insert_supplier_invoice(self.session, self.company, self.tenant.user_id, total=total, **values)
    await insert_row(
      self.session,
      "supplier_invoice_items",
      supplier_invoice_id=invoice_id,
      description="Rad 1",
      quantity=1,
      unit_price=total - vat,
      line_total=total - vat,
      vat_rate=Decimal("0.25"),
      vat_amount=vat,
      account_number="5410",
    )
    return str(invoice_id)

  async def voucher(self, *lines: tuple[str, Any, Any], day: str = "2026-06-01", description: str = "Verifikat", **values: Any) -> str:
    """A posted verifikat of (account, debit, credit) lines."""
    await self.chart(*(line[0] for line in lines))
    entry = await engine.create_journal_entry(
      self.session,
      self.company,
      self.tenant.user_id,
      {
        "fiscal_period_id": str(self.tenant.fiscal_period_id),
        "entry_date": day,
        "description": description,
        "source_type": "manual",
        "lines": [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in lines],
        **values,
      },
    )
    return str(entry["id"] if isinstance(entry, dict) else entry.id)

  async def document(self, entry_id: str | None = None) -> str:
    return str(await insert_document(self.session, self.tenant, UUID(entry_id) if entry_id else None))

  async def inbox_item(self, **columns: Any) -> str:
    return await insert_row(
      self.session, "invoice_inbox_items", **{"company_id": self.company, "user_id": self.tenant.user_id, "status": "received", **columns}
    )

  async def lock(self) -> None:
    """Lock the fiscal year."""
    await self.execute("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id", id=self.tenant.fiscal_period_id)

  # Reads.

  async def row(self, table: str, row_id: Any) -> dict[str, Any]:
    found = await db.one(self.session, f"SELECT * FROM {table} WHERE id = CAST(CAST(:id AS text) AS uuid)", {"id": str(row_id)})
    assert found is not None
    return found

  async def lines(self, entry_id: Any) -> dict[str, Decimal]:
    """Debit minus credit per account."""
    rows = await db.rows(
      self.session,
      """SELECT account_number, sum(debit_amount - credit_amount) AS net FROM journal_entry_lines
         WHERE journal_entry_id = CAST(CAST(:id AS text) AS uuid) GROUP BY 1 ORDER BY 1""",
      {"id": str(entry_id)},
    )
    return {r["account_number"]: Decimal(str(r["net"])) for r in rows}

  async def count(self, table: str, where: str = "true") -> int:
    return (await scalars(self.session, f"SELECT count(*) FROM {table} WHERE company_id = :c AND {where}", c=self.company))[0]

  async def execute(self, sql: str, **params: Any) -> None:
    await self.session.execute(text(sql), params)
