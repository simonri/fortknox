"""Port of the 'company_supplier_grant_candidate: the detector input' block of
tests/pg/company-grants-supplier-invoices.pg.test.ts (the rest of that file is purchasing.tests.03's).

Dropped: 'is for the service role only' (EXECUTE grants, PLAN 4.1 step 4). create_company_grant, revoke_company_grant
and set_company_grants_paused are agent's stubs, so the rule, its revocation and the pause are written as rows.
Accounted committed each invoice, so their operations have distinct created_at; here the clock is given one.
"""

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.parties.supplier_grant_candidate import (
  company_supplier_grant_candidate,
  grant_item_account_allowed,
  supplier_invoice_operation_pattern,
  supplier_invoice_operation_unfit,
)
from api.tests.fixtures.pg import Line, Seeded, insert_document, insert_posted_journal_entry, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SUPPLIER_ID = "3f0b9c1e-0000-4000-8000-00000000000a"
DOCUMENT_ID = "3f0b9c1e-0000-4000-8000-00000000000b"


def _json(value: Any) -> str:
  return json.dumps(value, default=lambda v: float(v) if isinstance(v, Decimal) else str(v))


def lines(amount: int = 1249, account: str = "6212", rate: str = "0.25") -> list[dict[str, Any]]:
  """One line at the rate: 1 249.00 at 25 % is 999.20 + 249.80."""
  net = (Decimal(amount) / (1 + Decimal(rate))).quantize(Decimal("0.01"))
  return [
    {
      "line_number": Decimal(1),
      "description": "Mobilabonnemang",
      "quantity": Decimal(1),
      "unit": "st",
      "unit_price": net,
      "line_total": net,
      "account_number": account,
      "vat_rate": Decimal(rate),
      "vat_amount": amount - net,
    }
  ]


class World:
  def __init__(self, seeded: Seeded, supplier_id: UUID) -> None:
    self.seeded = seeded
    self.supplier_id = supplier_id
    self.count = 0


async def seed_world(session: AsyncSession) -> World:
  s = await seed_company(session)
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
      SELECT :u, :c, n, 'Grant test', c, t, b FROM (VALUES
        ('2440', 2, 'liability', 'credit'), ('2641', 2, 'liability', 'debit'), ('6212', 6, 'expense', 'debit'),
        ('6540', 6, 'expense', 'debit')) AS a(n, c, t, b)
    """),
    {"u": s.user_id, "c": s.company_id},
  )
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, accounting_method, vat_registered) VALUES (:c, 'accrual', true)
      ON CONFLICT (company_id) DO UPDATE SET accounting_method = 'accrual', defer_invoice_booking = false
    """),
    {"c": s.company_id},
  )
  supplier_id = await scalar(
    session,
    "INSERT INTO suppliers (user_id, company_id, name, supplier_type) VALUES (:u, :c, 'Telia Sverige AB', 'swedish_business') RETURNING id",
    u=s.user_id,
    c=s.company_id,
  )
  return World(s, supplier_id)


async def approved_invoice(
  session: AsyncSession,
  w: World,
  *,
  amount: int = 1249,
  account: str = "6212",
  on: date = date(2026, 5, 1),
  params: dict[str, Any] | None = None,
  credited: bool = False,
  via_grant: UUID | None = None,
  committing: bool = False,
) -> None:
  """An inbox invoice the agent staged and the owner approved, registered and posted."""
  s = w.seeded
  w.count += 1
  ids = {"u": s.user_id, "c": s.company_id, "supplier": w.supplier_id}
  document_id = await insert_document(session, s, None)
  inbox_id = await scalar(
    session,
    "INSERT INTO invoice_inbox_items (user_id, company_id, document_id) VALUES (:u, :c, :d) RETURNING id",
    u=s.user_id,
    c=s.company_id,
    d=document_id,
  )
  items = lines(amount, account)
  staged = {
    "inbox_item_id": str(inbox_id),
    "supplier_id": str(w.supplier_id),
    "document_id": str(document_id),
    "supplier_invoice_number": f"F-{w.count}",
    "invoice_date": on.isoformat(),
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "subtotal": items[0]["line_total"],
    "vat_amount": items[0]["vat_amount"],
    "total": amount,
    "items": items,
    **(params or {}),
  }
  op_id = await scalar(
    session,
    """
    INSERT INTO pending_operations (company_id, user_id, operation_type, title, params, preview_data, actor_type, actor_label, risk_level,
                                    status, created_at)
    VALUES (:c, :u, 'create_supplier_invoice_from_inbox', 'Leverantörsfaktura: Telia', CAST(:p AS jsonb), CAST(:pv AS jsonb), 'api_key',
            'Agent key', 'medium', 'pending', now() - interval '1 hour' + make_interval(secs => :n))
    RETURNING id
    """,
    c=s.company_id,
    u=s.user_id,
    p=_json(staged),
    pv=_json({"total": amount}),
    n=w.count,
  )
  entry = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=w.count,
    entry_date=on,
    source_type="supplier_invoice_registered",
    committed_at=await scalar(session, "SELECT now()"),
    lines=(
      Line(account, debit_amount=items[0]["line_total"]),
      Line("2641", debit_amount=items[0]["vat_amount"]),
      Line("2440", credit_amount=amount),
    ),
  )
  invoice_id = await scalar(
    session,
    """
    INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, total,
                                   registration_journal_entry_id)
    VALUES (:u, :c, :supplier, :n, :number, :on, '2026-12-31', :total, :entry) RETURNING id
    """,
    **ids,
    n=2 * w.count,
    number=f"F-{w.count}",
    on=on,
    total=amount,
    entry=entry,
  )
  if credited:
    await session.execute(
      text("""
        INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, total,
                                       is_credit_note, credited_invoice_id, status)
        VALUES (:u, :c, :supplier, :n, :number, :on, '2026-12-31', :total, true, :invoice, 'credited')
      """),
      {**ids, "n": 2 * w.count + 1, "number": f"K-{w.count}", "on": on, "total": -amount, "invoice": invoice_id},
    )
  # The executor links the inbox item before it emits the event; the operation is still 'committing' then.
  await session.execute(text("UPDATE invoice_inbox_items SET created_supplier_invoice_id = :si WHERE id = :id"), {"si": invoice_id, "id": inbox_id})
  await session.execute(
    text("UPDATE pending_operations SET status = :status WHERE id = :id"), {"status": "committing" if committing else "committed", "id": op_id}
  )
  if via_grant:
    await session.execute(
      text("""
        INSERT INTO company_grant_uses (company_id, grant_id, grant_version, pending_operation_id, entry_date, amount_sek, status, committed_at)
        VALUES (:c, :g, 1, :op, :on, :amount, 'committed', now())
      """),
      {"c": s.company_id, "g": via_grant, "op": op_id, "on": on, "amount": amount},
    )


async def insert_grant(session: AsyncSession, w: World) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO company_grants (company_id, operation_type, counterparty_key, counterparty_label, version, direction, vat_treatment,
                                line_accounts, amount_limit_sek, accepted_by, accepted_actor_type, supplier_id, item_lines)
    VALUES (:c, 'create_supplier_invoice_from_inbox', 'supplier:' || CAST(CAST(:s AS uuid) AS text), 'Telia Sverige AB', 1, 'out', 'standard_25',
            ARRAY['2440','2641','6212'], 1500, :u, 'user', :s, ARRAY['6212:25'])
    RETURNING id
    """,
    c=w.seeded.company_id,
    u=w.seeded.user_id,
    s=w.supplier_id,
  )


async def candidate(session: AsyncSession, w: World) -> dict[str, Any]:
  return await company_supplier_grant_candidate(session, w.seeded.company_id, w.supplier_id, 5)


@pytest.mark.asyncio
class TestCompanySupplierGrantCandidate:
  async def test_proposes_after_five_approved_invoices_the_same_way_the_fifth_still_committing(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    for i, amount in enumerate([1249, 1249, 1349, 1249, 1499]):
      await approved_invoice(session, w, amount=amount, on=date(2026, i + 1, 3), committing=i == 4)
    assert await candidate(session, w) == {
      "candidate": True,
      "supplier_id": str(w.supplier_id),
      "counterparty_label": "Telia Sverige AB",
      "pattern": {
        "vat_treatment": "standard_25",
        "reverse_charge_kind": None,
        "item_lines": ["6212:25"],
        "line_accounts": ["2440", "2641", "6212"],
      },
      "booking_count": 5,
      "max_amount_sek": 1499,
      "last_booked": "2026-05-03",
    }

  async def test_does_not_propose_with_four_one_booked_another_way_one_credited_dimensions_or_a_rule_in_place(self, session: AsyncSession) -> None:
    w = await seed_world(session)

    async def five(**kw: Any) -> None:
      for _ in range(5):
        await approved_invoice(session, w, **kw)

    for _ in range(4):
      await approved_invoice(session, w)
    assert await candidate(session, w) == {"candidate": False, "reason": "not_enough", "booking_count": 4}
    await approved_invoice(session, w, account="6540")
    assert await candidate(session, w) == {"candidate": False, "reason": "not_consistent", "booking_count": 5}
    await five()
    assert (await candidate(session, w))["candidate"] is True
    # Booked another way, but credited since: it is no evidence either way.
    await approved_invoice(session, w, account="6540", credited=True)
    credited = await candidate(session, w)
    assert (credited["candidate"], credited["booking_count"]) == (True, 5)
    await approved_invoice(session, w, params={"default_dimensions": {"6": "P1"}})
    assert await candidate(session, w) == {"candidate": False, "reason": "not_consistent", "booking_count": 5}
    await five()
    grant = await insert_grant(session, w)
    assert await candidate(session, w) == {"candidate": False, "reason": "has_grant"}
    await session.execute(
      text("UPDATE company_grants SET revoked_at = now(), revoked_by = :u, revoked_reason = 'revoked' WHERE id = :g"), {"u": w.seeded.user_id, "g": grant}
    )
    # What a rule let through is never evidence for the next rule: with it, these would be booked another way.
    await five(via_grant=grant, account="6540")
    evidence = await candidate(session, w)
    assert (evidence["candidate"], evidence["booking_count"], evidence["pattern"]["item_lines"]) == (True, 5, ["6212:25"])

  async def test_does_not_propose_while_paused_for_a_company_that_books_later_or_a_supplier_not_in_it(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    for _ in range(5):
      await approved_invoice(session, w)
    company = {"c": w.seeded.company_id}
    await session.execute(text("INSERT INTO company_grant_settings (company_id, paused) VALUES (:c, true)"), company)
    assert await candidate(session, w) == {"candidate": False, "reason": "paused"}
    await session.execute(text("UPDATE company_grant_settings SET paused = false WHERE company_id = :c"), company)
    assert (await candidate(session, w))["candidate"] is True
    await session.execute(text("UPDATE company_settings SET accounting_method = 'cash' WHERE company_id = :c"), company)
    assert await candidate(session, w) == {"candidate": False, "reason": "registration_not_booked"}
    other = await seed_world(session)
    assert await company_supplier_grant_candidate(session, other.seeded.company_id, w.supplier_id, 5) == {"candidate": False, "reason": "supplier_not_found"}


def staged(**params: Any) -> dict[str, Any]:
  return {
    "supplier_id": SUPPLIER_ID.upper(),
    "document_id": DOCUMENT_ID,
    "invoice_date": "2026-06-01",
    "currency": "SEK",
    "vat_treatment": "standard_25",
    "total": Decimal(1249),
    "items": [*lines(625, "6540"), *lines(624, "6212", "0.06")],
    **params,
  }


class TestOperationPattern:
  def test_reads_what_the_operation_books(self) -> None:
    assert supplier_invoice_operation_pattern(staged(), {"total": Decimal("1249.00")}, "swedish_business") == {
      "supplier_id": SUPPLIER_ID,
      "invoice_date": "2026-06-01",
      "vat_treatment": "standard_25",
      "reverse_charge_kind": None,
      "item_lines": ["6212:6", "6540:25"],
      "amount_sek": Decimal("1249.00"),
    }

  @pytest.mark.parametrize(
    ("supplier_type", "kind"),
    [("eu_business", "eu_services"), ("non_eu_business", "non_eu_services"), ("swedish_business", "domestic_services")],
  )
  def test_takes_the_reverse_charge_kind_from_the_supplier_type(self, supplier_type: str, kind: str) -> None:
    pattern = supplier_invoice_operation_pattern(staged(vat_treatment="reverse_charge"), {"total": Decimal(1249)}, supplier_type)
    assert pattern is not None
    assert pattern["reverse_charge_kind"] == kind
    assert supplier_invoice_operation_pattern(staged(vat_treatment="reverse_charge"), {"total": Decimal(1249)}, None) is None

  @pytest.mark.parametrize(
    "params",
    [
      {"items": []},
      {"supplier_id": "telia"},
      {"total": "1249"},
      {"total": Decimal(1250)},
      {"invoice_date": "2026-02-30"},
      {"vat_treatment": ""},
      {"items": lines(1249, "62")},
      {"items": lines(1249, "6212", "0.2")},
      {"items": ["6212"]},
    ],
  )
  def test_is_none_when_it_cannot_be_read(self, params: dict[str, Any]) -> None:
    assert supplier_invoice_operation_pattern(staged(**params), {"total": Decimal(1249)}, "swedish_business") is None


class TestOperationUnfit:
  def test_a_plain_registration_fits(self) -> None:
    assert supplier_invoice_operation_unfit(staged(), {"total": Decimal(1249)}) is None

  @pytest.mark.parametrize(
    ("params", "preview", "reason"),
    [
      ({"mode": "register_booked"}, {}, "register_booked"),
      ({"payee": "x"}, {}, "unsupported_params"),
      ({"items": [{**lines()[0], "asset_id": "x"}]}, {}, "unsupported_params"),
      ({"items": ["x"]}, {}, "pattern_unreadable"),
      ({"currency": "EUR"}, {}, "foreign_currency"),
      ({"exchange_rate": Decimal(1)}, {}, "foreign_currency"),
      ({"default_dimensions": {"6": "P1"}}, {}, "dimensions"),
      ({"items": [{**lines()[0], "dimensions": {"1": "KS"}}]}, {}, "dimensions"),
      ({"items": [{**lines()[0], "apply_slp": True}]}, {}, "special_payroll_tax"),
      ({"total": Decimal(0)}, {}, "credit_note"),
      ({"subtotal": Decimal(-1)}, {}, "credit_note"),
      ({"items": [{**lines()[0], "line_total": Decimal(-1)}]}, {}, "negative_line"),
      ({}, {"invoice_account": None}, "payment_details"),
      ({}, {"payment_reference_reused": True}, "payment_reference_reused"),
      ({}, {"filed_vat_periods": []}, "filed_vat_period"),
      ({}, {"compliance_warning": "x"}, "payment_details"),
      ({}, {"payable_recomputed": True}, "preview_warning"),
      ({"document_id": None}, {}, "underlag_missing"),
    ],
  )
  def test_names_what_no_grant_covers(self, params: dict[str, Any], preview: dict[str, Any], reason: str) -> None:
    assert supplier_invoice_operation_unfit(staged(**params), preview) == reason


class TestGrantItemAccountAllowed:
  @pytest.mark.parametrize("account", ["3740", "4000", "6069", "6080", "7629", "7640", "7999"])
  def test_allows_cost_accounts_and_rounding(self, account: str) -> None:
    assert grant_item_account_allowed(account) is True

  @pytest.mark.parametrize("account", [None, "", "3001", "6070", "6079", "7630", "7639", "8000", "62120"])
  def test_refuses_representation_and_everything_else(self, account: str | None) -> None:
    assert grant_item_account_allowed(account) is False
