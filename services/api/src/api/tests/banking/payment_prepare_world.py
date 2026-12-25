"""A company that can prepare bank payments: a Företagskonto at SEB behind a business connection, the paid plan, a payments provider, and a
supplier with a bankgiro; and what the skattekonto payment reads from its neighbours (skattekonto rows, the synced saldo, AGI
declarations), with the owners' answers faked while they are stubs (PLAN 4.10)."""

import json
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent import service as agent_service
from api.companies import capabilities
from api.invoices.service import OperationOutcome
from api.models.user import User
from api.money import round_ore
from api.payment_files.luhn import luhn_check_digit
from api.reports import service as reports_service
from api.skatteverket import service as skatteverket_service
from api.tax import service as tax_service
from api.tests.banking.conftest import insert_bank_connection, insert_cash_account
from api.tests.banking.payment_order_world import PaymentOrderWorld
from api.tests.banking.test_payments_batch_service import insert_invoice
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.transactions.payments import create_orders
from api.transactions.payments.bank_days import next_bank_day_iso
from api.transactions.payments.order_prepare_skattekonto import prepare_skattekonto_payment_order
from api.vat import service as vat_service
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

IBAN = "SE3550000000054910000003"
OCR = "1655446688087"
DUE = "2026-11-12"
"""A Thursday: Q3 2026 moms and the October AGI are due, and Skatteverket draws the next charge."""


class PrepareWorld(PaymentOrderWorld):
  supplier: UUID
  created: list[dict[str, Any]]

  @classmethod
  async def build(cls, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> "PrepareWorld":
    connection = await insert_bank_connection(session, company, user.id, bank_name="SEB")
    await session.execute(text("UPDATE bank_connections SET psu_type = 'business' WHERE id = :id"), {"id": connection})
    account = await insert_cash_account(session, company, ledger_account="1920", iban=IBAN, name="Företagskonto", bank_connection_id=connection)
    world = cls(session, company, user, account, monkeypatch)
    world.supplier, world.created = uuid4(), []
    world.bank()

    async def paid(*_: Any, **__: Any) -> bool:
      return True

    monkeypatch.setattr(capabilities, "has_capability", paid)
    return world

  async def settings(self, **columns: Any) -> None:
    values = {"user_id": self.user, "company_id": self.company, **columns}
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in columns)
    await self.session.execute(
      text(f"""INSERT INTO company_settings ({", ".join(values)}) VALUES ({", ".join(f":{c}" for c in values)})
               ON CONFLICT (company_id) DO UPDATE SET {updates}"""),
      values,
    )

  async def invoice(self, number: str, **overrides: Any) -> str:
    """An approved invoice of 737.50 kr due 2026-10-20 with an OCR, from the world's one supplier."""
    values = {"supplier_invoice_number": number, "due_date": "2026-10-20", "payment_reference": "4400112233", **overrides}
    return await insert_invoice(self.session, self.company, self.user, supplier_id=self.supplier, supplier={"name": "Derome Bygg AB"}, **values)

  async def orders(self, status: str = "draft") -> list[dict[str, Any]]:
    rows = await self.session.execute(
      text("SELECT * FROM payment_orders WHERE company_id = :c AND status = :s ORDER BY created_at, id"), {"c": self.company, "s": status}
    )
    return [dict(row) for row in rows.mappings()]

  async def written(self) -> tuple[int, int]:
    """How many orders and order events the company has."""
    row = (
      await self.session.execute(
        text("""SELECT (SELECT count(*) FROM payment_orders WHERE company_id = :c), (SELECT count(*) FROM payment_order_events WHERE company_id = :c)"""),
        {"c": self.company},
      )
    ).one()
    return row[0], row[1]

  def refusing(self, rpc: str, code: str, details: Any = None) -> None:
    """The RPC refuses, whatever it is asked."""

    async def refuse(*_: Any, **__: Any) -> dict[str, Any]:
      return {"ok": False, "code": code, "details": details}

    self.monkeypatch.setattr(create_orders, rpc, refuse)


class SkattekontoWorld(PrepareWorld):
  TODAY = "2026-10-16"
  """A Friday."""

  async def org(self, number: str | None, entity_type: str = "aktiebolag") -> None:
    await self.session.execute(
      text("UPDATE companies SET org_number = :o, entity_type = :t WHERE id = :c"),
      {"o": number, "t": entity_type, "c": self.company},
    )

  async def charges(self, *rows: tuple[str, int]) -> None:
    """The upcoming skattekonto charges: (due day, amount)."""
    await self.session.execute(text("DELETE FROM skattekonto_transactions WHERE company_id = :c"), {"c": self.company})
    for day, amount in rows:
      await self.session.execute(
        text("""
          INSERT INTO skattekonto_transactions (company_id, dedup_key, transaktionsdatum, forfallodatum, transaktionstext, belopp_skatteverket, status)
          VALUES (:c, :k, :d, :d, 'Debitering', :a, 'upcoming')
        """),
        {"c": self.company, "k": str(uuid4()), "d": date.fromisoformat(day), "a": amount},
      )

  async def saldo(self, saldo: int, ocr: str | None = None) -> None:
    """The saldo Skatteverket reported 2026-10-15 06:00 UTC."""
    value = {"saldo": {"saldoSkatteverket": saldo, **({"ocrNummer": ocr} if ocr else {})}, "fetchedAt": 1792044000000}
    await self.session.execute(text("DELETE FROM extension_data WHERE company_id = :c AND extension_id = 'skatteverket'"), {"c": self.company})
    await self.session.execute(
      text("""INSERT INTO extension_data (user_id, company_id, extension_id, key, value)
              VALUES (:u, :c, 'skatteverket', 'skattekonto_balance_snapshot', CAST(:v AS jsonb))"""),
      {"u": self.user, "c": self.company, "v": json.dumps(value)},
    )

  async def agi(self, month: int, status: str = "submitted", **columns: Any) -> None:
    """The month's declaration: 18 000 in skatt and 12 568 in avgifter, 30 568 together."""
    values = {"total_tax": 18000, "total_avgifter": 12568, "tax_paid_at": None, "salary_run_id": None, **columns}
    await self.session.execute(text("DELETE FROM agi_declarations WHERE company_id = :c AND period_month = :m"), {"c": self.company, "m": month})
    await self.session.execute(
      text(f"""
        INSERT INTO agi_declarations (company_id, user_id, period_year, period_month, xml_content, individuppgifter, status, {", ".join(values)})
        VALUES (:c, :u, 2026, :m, '<x/>', '[]', :s, {", ".join(f":{k}" for k in values)})
      """),
      {"c": self.company, "u": self.user, "m": month, "s": status, **values},
    )

  async def salary_run(self, month: int, payment_date: str) -> UUID:
    return (
      await self.session.execute(
        text("""INSERT INTO salary_runs (company_id, user_id, period_year, period_month, payment_date, status)
                VALUES (:c, :u, 2026, :m, :d, 'approved') RETURNING id"""),
        {"c": self.company, "u": self.user, "m": month, "d": date.fromisoformat(payment_date)},
      )
    ).scalar_one()

  async def tax_order(self, status: str = "draft", amount: str = "737.5", day: str = "2026-11-11", **columns: Any) -> UUID:
    """An order to the skattekonto on `day`, in the state and with the columns a case needs."""
    unsent = status in ("draft", "approved")
    order = await self.waiting("accepted" if status == "executed" else status, in_signing=False)
    values: dict[str, Any] = {"status": status, "amount": Decimal(amount), "requested_execution_date": date.fromisoformat(day)}
    await self.change("payment_orders", order, {**values, **({"submitted_at": None, "provider_payment_product": None} if unsent else {}), **columns})
    return order

  async def prepare(self, **input_: Any) -> OperationOutcome:
    return await prepare_skattekonto_payment_order(self.ctx, {"cashAccountId": str(self.account), "today": self.TODAY, **input_})

  def vat(self, *, ruta10: str = "96755.6", ruta48: str = "19351.3", filed: bool = True) -> list[Any]:
    """The quarter's momsdeklaration, due DUE: 96 755 - 19 351 = 77 404 as filed. Only the third quarter is due then. Answers the periods
    that were computed."""
    computed: list[Any] = []

    async def compute(_session: Any, _company: Any, period_type: str, year: int, period: int, **_: Any) -> dict[str, Any]:
      computed.append((period_type, year, period))
      rutor = {"ruta10": Decimal(ruta10), "ruta48": Decimal(ruta48)}
      return {"declaration": {"rutor": rutor, "period": {"start": "2026-07-01", "end": "2026-09-30"}}}

    async def deadline(_session: Any, _company: Any, input_: Mapping[str, Any]) -> dict[str, Any]:
      is_q3 = (input_["periodType"], input_["year"], input_["period"]) == ("quarterly", 2026, 3)
      return {"tax_period": f"{input_['year']}-Q{input_['period']}", "due_date": DUE if is_q3 else "2026-08-17", "filed": filed}

    self.monkeypatch.setattr(reports_service, "compute_vat_declaration", compute)
    self.monkeypatch.setattr(vat_service, "vat_period_deadline", deadline)
    return computed


def refused(outcome: OperationOutcome) -> tuple[str | None, Any]:
  assert outcome.ok is False
  return outcome.code, outcome.details


def install_skattekonto_owners(monkeypatch: pytest.MonkeyPatch) -> None:
  """What the owners of the declarations and the skattekonto answer, read from the same rows as theirs."""
  fake_if_stubbed(monkeypatch, agent_service, "list_skattekonto_payment_due", _list_skattekonto_payment_due)
  fake_if_stubbed(monkeypatch, skatteverket_service, "resolve_skattekonto_ocr", _resolve_skattekonto_ocr)
  fake_if_stubbed(monkeypatch, skatteverket_service, "read_reported_skattekonto_saldo", _read_reported_skattekonto_saldo)
  fake_if_stubbed(monkeypatch, tax_service, "get_agi_payment_due_date", _get_agi_payment_due_date)
  fake_if_stubbed(monkeypatch, tax_service, "read_agi_payment_period_conflict", _read_agi_payment_period_conflict)
  fake_if_stubbed(monkeypatch, reports_service, "build_filed_amounts", _build_filed_amounts)


async def _snapshot(session: AsyncSession, company_id: Any) -> dict[str, Any]:
  sql = "SELECT value FROM extension_data WHERE company_id = :c AND extension_id = 'skatteverket' AND key = 'skattekonto_balance_snapshot'"
  return (await session.execute(text(sql), {"c": company_id})).scalar_one_or_none() or {}


async def _read_reported_skattekonto_saldo(session: AsyncSession, company_id: Any) -> dict[str, Any] | None:
  value = await _snapshot(session, company_id)
  if not value:
    return None
  fetched = datetime(1970, 1, 1) + timedelta(milliseconds=value["fetchedAt"])
  return {"saldo": Decimal(value["saldo"]["saldoSkatteverket"]), "fetched_at": f"{fetched.isoformat()}.000Z"}


async def _resolve_skattekonto_ocr(session: AsyncSession, company_id: Any, org_number: str, entity_type: str) -> str:
  if reported := (await _snapshot(session, company_id)).get("saldo", {}).get("ocrNummer"):
    return reported
  if not org_number:
    raise ValueError("no organisation number")
  redovisare = ("16" if entity_type == "aktiebolag" else "19") + org_number.replace("-", "")
  return f"{redovisare}{luhn_check_digit(redovisare)}"


async def _list_skattekonto_payment_due(session: AsyncSession, company_id: Any, today: str) -> dict[str, Any] | None:
  rows = (
    await session.execute(
      text("""SELECT coalesce(forfallodatum, transaktionsdatum)::text AS due, belopp_skatteverket AS amount FROM skattekonto_transactions
               WHERE company_id = :c AND status = 'upcoming' AND coalesce(forfallodatum, transaktionsdatum) >= CAST(CAST(:t AS text) AS date)"""),
      {"c": company_id, "t": today},
    )
  ).all()
  if not rows:
    return None
  due = min(row.due for row in rows)
  charged = [row.amount for row in rows if row.due == due]
  charge = round_ore(abs(sum(charged)))
  reported = await _read_reported_skattekonto_saldo(session, company_id)
  balance = round_ore(reported["saldo"]) if reported else None
  underway = (
    await session.execute(
      text("""SELECT coalesce(sum(amount), 0) FROM payment_orders WHERE company_id = :c AND purpose = 'skattekonto' AND status = 'executed'
                 AND executed_at > CAST(CAST(:f AS text) AS timestamptz)"""),
      {"c": company_id, "f": reported["fetched_at"] if reported else "-infinity"},
    )
  ).scalar_one()
  amount = round_ore(charge - (balance or 0) - underway)
  if amount <= 0:
    return None
  return {"due": due, "charge": charge, "balance": balance, "amount": amount, "count": len(charged), "ocr": None, "bankgiro": "5050-1055"}


def _get_agi_payment_due_date(year: int, month: int, settings: Mapping[str, Any]) -> str:
  year, month = (year + 1, 1) if month == 12 else (year, month + 1)
  over_40m = settings["vat_registered"] and settings["vat_taxable_base_over_40m"]
  return next_bank_day_iso(f"{year}-{month:02d}-{17 if month in ((1,) if over_40m else (1, 8)) else 12}")


async def _read_agi_payment_period_conflict(session: AsyncSession, company_id: Any, declaration: Mapping[str, Any]) -> dict[str, Any] | None:
  if declaration["status"] in tax_service.AGI_RECEIPT_STATUSES:
    return None
  period = f"{declaration['period_year']}-{declaration['period_month']:02d}"
  other = (
    await session.execute(
      text("""SELECT id::text AS id, period_year, period_month, payment_date::text AS paid FROM salary_runs
               WHERE company_id = :c AND to_char(payment_date, 'YYYY-MM') = :p AND id IS DISTINCT FROM :own ORDER BY payment_date LIMIT 1"""),
      {"c": company_id, "p": period, "own": declaration["salary_run_id"]},
    )
  ).one_or_none()
  if other is None:
    return None
  named = f"Lönekörningen för {other.period_year}-{other.period_month:02d} med utbetalning {other.paid}"
  message = f"{named} hör också till redovisningsperiod {period}. Den räknar bara med en, så dess belopp betalas inte från Accounted."
  return {"code": "AGI_PAYMENT_PERIOD_CONFLICT", "details": {"period": period, "other_salary_run_id": other.id}, "messageSv": message, "messageEn": ""}


def _build_filed_amounts(rutor: Mapping[str, Decimal]) -> dict[str, Any]:
  return {"net": Decimal(int(rutor["ruta10"]) - int(rutor["ruta48"]))}
