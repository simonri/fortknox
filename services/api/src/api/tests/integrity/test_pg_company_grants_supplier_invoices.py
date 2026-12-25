"""Port of tests/pg/company-grants-supplier-invoices.pg.test.ts: grants slice 2 against the real schema (Accounted's
migrations 20261018100000-100300), a known supplier's invoice from the inbox, registered and booked without a person
when it matches the company's rule exactly.

The rule's shape and its creation (only an owner or admin, only as the person approving in the app, a supplier by id,
line bookings on accounts a grant may book), and above all the claim gate: every refusal it names for a staged
create_supplier_invoice_from_inbox is driven here, and for each the staged operation is asserted still pending with no
use recorded. Then the completion against the registration verifikat, the review list and the revocation's postings.

- run: the shape CHECKs on company_grants (kept DDL; the rule inserted directly, as the constraint sees any writer) and
  the accounts a line may use (api.parties.supplier_grant_candidate).
- needs_stub: everything driven through the grant RPCs, whose only callers are agent's (as in test_pg_company_grants.py).
- elsewhere: the three company_supplier_grant_candidate cases of the last block run in
  tests/parties/test_supplier_grant_candidate_pg.py, with the port of the function.
- not ported: 'is for the service role only' (EXECUTE grants to database roles, PLAN 4.1 step 4). The slice 1 overload of
  create_company_grant is the one Python function called without a supplier.

The end-to-end walk through the application is purchasing.tests.03's
tests/pg/grants-supplier-invoices-exit-check.pg.test.ts.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent.service import (
  complete_company_grant_use,
  create_company_grant,
  list_company_grant_postings,
  release_company_grant_use,
  revoke_company_grant,
  set_company_grants_paused,
)
from api.parties.supplier_grant_candidate import grant_item_account_allowed
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_company_member,
  insert_document,
  insert_posted_journal_entry,
  insert_user,
  refused,
  scalar,
  seed_company,
)
from api.tests.integrity.test_pg_company_grants import claim, expect_refused, insert_key, matches, to_json
from api.tests.parties.test_supplier_grant_candidate_pg import lines
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

OPERATION = "create_supplier_invoice_from_inbox"
CREATE = pytest.mark.needs_stub("api.agent.service.create_company_grant")
CLAIM = pytest.mark.needs_stub("api.agent.service.claim_company_grant")
REVOKE = pytest.mark.needs_stub("api.agent.service.revoke_company_grant")
COMPLETE = pytest.mark.needs_stub("api.agent.service.complete_company_grant_use")
LIST = pytest.mark.needs_stub("api.agent.service.list_company_grant_postings")

RC_RULE: dict[str, Any] = {
  "vat": "reverse_charge",
  "kind": "eu_services",
  "item_lines": ["6540:0"],
  "line_accounts": ["2440", "2614", "2645", "4535", "4598", "6540"],
}

_UNSET: Any = object()


@dataclass
class World:
  seeded: Seeded
  api_key_id: UUID
  supplier_id: UUID
  voucher: int = 0

  @property
  def user_id(self) -> UUID:
    return self.seeded.user_id

  @property
  def company_id(self) -> UUID:
    return self.seeded.company_id


@dataclass(frozen=True)
class Inbox:
  id: UUID
  document_id: UUID | None


async def insert_supplier(session: AsyncSession, seeded: Seeded, *, name: str = "Telia Sverige AB", supplier_type: str = "swedish_business") -> UUID:
  return await scalar(
    session,
    "INSERT INTO suppliers (user_id, company_id, name, supplier_type) VALUES (:u, :c, :n, :t) RETURNING id",
    u=seeded.user_id,
    c=seeded.company_id,
    n=name,
    t=supplier_type,
  )


async def seed_world(session: AsyncSession, *, key_limit: int | None = None, supplier_type: str = "swedish_business") -> World:
  seeded = await seed_company(session)
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
      SELECT :u, :c, n, 'Grant test', c, t, b FROM (VALUES
        ('1930', 1, 'asset', 'debit'), ('2440', 2, 'liability', 'credit'), ('2614', 2, 'liability', 'credit'),
        ('2641', 2, 'liability', 'debit'), ('2645', 2, 'liability', 'debit'), ('3740', 3, 'revenue', 'credit'),
        ('4535', 4, 'expense', 'debit'), ('4598', 4, 'expense', 'credit'), ('6211', 6, 'expense', 'debit'),
        ('6212', 6, 'expense', 'debit'), ('6540', 6, 'expense', 'debit'), ('6072', 6, 'expense', 'debit')) AS a(n, c, t, b)
    """),
    {"u": seeded.user_id, "c": seeded.company_id},
  )
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, accounting_method, vat_registered) VALUES (:c, 'accrual', true)
      ON CONFLICT (company_id) DO UPDATE SET accounting_method = 'accrual', defer_invoice_booking = false
    """),
    {"c": seeded.company_id},
  )
  key = await insert_key(session, seeded.user_id, seeded.company_id, limit=key_limit)
  return World(seeded, key, await insert_supplier(session, seeded, supplier_type=supplier_type))


async def insert_inbox_item(
  session: AsyncSession, w: World, *, document_id: UUID | None = _UNSET, kind_hint: str | None = None, document_kind: str = "supplier_invoice"
) -> Inbox:
  document = await insert_document(session, w.seeded, None) if document_id is _UNSET else document_id
  item_id = await scalar(
    session,
    """
    INSERT INTO invoice_inbox_items (user_id, company_id, document_id, kind_hint, extracted_data)
    VALUES (:u, :c, :d, :k, CAST(:x AS jsonb)) RETURNING id
    """,
    u=w.user_id,
    c=w.company_id,
    d=document,
    k=kind_hint,
    x=to_json({"documentKind": document_kind}),
  )
  return Inbox(item_id, document)


async def stage_invoice(
  session: AsyncSession,
  w: World,
  *,
  items: Sequence[Mapping[str, Any]] | None = None,
  params: Mapping[str, Any] | None = None,
  preview: Mapping[str, Any] | None = None,
  inbox: Inbox | None = None,
  on: str = "2026-06-01",
  vat: str = "standard_25",
  actor_type: str = "api_key",
  actor_id: UUID | None = _UNSET,
  supplier_id: UUID | None = None,
  batch_id: UUID | None = None,
) -> UUID:
  """What gnubok_create_supplier_invoice_from_inbox stages: one line of 1 249 kr on 6212 at 25 % unless told otherwise."""
  inbox = inbox or await insert_inbox_item(session, w)
  items = lines() if items is None else items
  subtotal = sum((Decimal(i["line_total"]) for i in items), Decimal(0))
  vat_amount = sum((Decimal(i["vat_amount"]) for i in items), Decimal(0))
  total = subtotal + vat_amount
  all_params = {
    "inbox_item_id": inbox.id,
    "supplier_id": supplier_id or w.supplier_id,
    "document_id": inbox.document_id,
    "supplier_invoice_number": f"F-{uuid4().hex[:8]}",
    "invoice_date": on,
    "due_date": "2026-07-01",
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": vat,
    "payment_reference": None,
    "subtotal": subtotal,
    "vat_amount": vat_amount,
    "total": total,
    "notes": None,
    "items": items,
    **(params or {}),
  }
  shown = ("inbox_item_id", "supplier_id", "supplier_invoice_number", "invoice_date", "due_date", "vat_treatment")
  preview_data = {
    **{key: all_params[key] for key in shown},
    "supplier_resolution": "matched",
    "due_date_source": "extracted",
    "currency": "SEK",
    "exchange_rate": None,
    "exchange_rate_source": "not_applicable",
    "payment_reference": None,
    "subtotal": subtotal,
    "vat_amount": vat_amount,
    "total": total,
    "line_count": len(items),
    "items_preview": items[:5],
    "will_post_journal_entry": True,
    "will": "register supplier invoice (status=registered), attach the inbox document, post a registration journal entry on confirm",
    **(preview or {}),
  }
  return await scalar(
    session,
    """
    INSERT INTO pending_operations (company_id, user_id, operation_type, title, params, preview_data, actor_type, actor_id, actor_label,
                                    risk_level, status, batch_id)
    VALUES (:c, :u, 'create_supplier_invoice_from_inbox', 'Leverantörsfaktura: Telia', CAST(:p AS jsonb), CAST(:pv AS jsonb), :at, :aid,
            'Agent key', 'medium', 'pending', :batch)
    RETURNING id
    """,
    c=w.company_id,
    u=w.user_id,
    p=to_json(all_params),
    pv=to_json(preview_data),
    at=actor_type,
    aid=w.api_key_id if actor_id is _UNSET else actor_id,
    batch=batch_id,
  )


async def create_supplier_grant(
  session: AsyncSession,
  w: World,
  *,
  decided_by: UUID | None = None,
  actor_type: str | None = "user",
  supplier_id: UUID | None = _UNSET,
  item_lines: list[str] | None = _UNSET,
  line_accounts: list[str] | None = None,
  vat: str | None = "standard_25",
  kind: str | None = None,
  limit: int = 1500,
  monthly: int | None = None,
  scope: str = "any",
  credential_id: UUID | None = None,
  category: str | None = None,
  account_number: str | None = None,
  counterparty_key: str | None = None,
) -> dict[str, Any]:
  return await create_company_grant(
    session,
    w.company_id,
    decided_by or w.user_id,
    actor_type,
    "anna@example.se",
    None,
    OPERATION,
    counterparty_key,
    "Telia Sverige AB",
    "out",
    category,
    vat,
    kind,
    account_number,
    line_accounts if line_accounts is not None else ["2440", "2641", "6212"],
    limit,
    monthly,
    scope,
    credential_id,
    {"booking_count": 5},
    supplier_id=w.supplier_id if supplier_id is _UNSET else supplier_id,
    item_lines=["6212:25"] if item_lines is _UNSET else item_lines,
  )


async def post_registration(session: AsyncSession, w: World, *, account: str = "6212", on: date = date(2026, 6, 1)) -> UUID:
  """The registration verifikat createSupplierInvoiceRegistrationEntry posts for a plain invoice of 1 249 kr."""
  w.voucher += 1
  return await insert_posted_journal_entry(
    session,
    w.seeded,
    voucher_number=w.voucher,
    entry_date=on,
    source_type="supplier_invoice_registered",
    lines=(Line(account, debit_amount="999.2"), Line("2641", debit_amount="249.8"), Line("2440", credit_amount=1249)),
  )


async def commit_operation(session: AsyncSession, op: UUID, entry: UUID, **result: Any) -> UUID:
  """The operation as the executor leaves it; answers the supplier invoice its result names."""
  supplier_invoice_id = uuid4()
  data = {"supplier_invoice_id": supplier_invoice_id, "registration_journal_entry_id": entry, **result}
  await session.execute(
    text("UPDATE pending_operations SET status = 'committed', resolved_at = now(), result_data = CAST(:r AS jsonb) WHERE id = :id"),
    {"r": to_json(data), "id": op},
  )
  return supplier_invoice_id


def as_strings(row: Mapping[str, Any], keys: Sequence[str]) -> dict[str, Any]:
  return {key: str(row[key]) if isinstance(row[key], UUID) else row[key] for key in keys}


class TestTheShapeOfASupplierRule:
  async def test_the_table_keeps_a_supplier_rule_in_its_own_shape_whoever_writes_it(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    insert = """
      INSERT INTO company_grants (company_id, operation_type, counterparty_key, counterparty_label, version, direction, category, vat_treatment,
                                  reverse_charge_kind, account_number, line_accounts, amount_limit_sek, accepted_by, accepted_actor_type,
                                  supplier_id, item_lines, revoked_at, revoked_reason)
      VALUES (:company_id, 'create_supplier_invoice_from_inbox', :counterparty_key, 'Telia Sverige AB', :version, :direction, :category,
              :vat_treatment, NULL, :account_number, :line_accounts, 1500, :accepted_by, 'user', :supplier_id, :item_lines, now(), 'revoked')
    """
    valid: dict[str, Any] = {
      "company_id": w.company_id,
      "counterparty_key": f"supplier:{w.supplier_id}",
      "version": 1,
      "direction": "out",
      "category": None,
      "vat_treatment": "standard_25",
      "account_number": None,
      "line_accounts": ["2440", "2641", "6212"],
      "accepted_by": w.user_id,
      "supplier_id": w.supplier_id,
      "item_lines": ["6212:25"],
    }
    wrong: list[tuple[str, dict[str, Any]]] = [
      ("a category", {"category": "expense_software"}),
      ("a business account", {"account_number": "6212"}),
      ("another key", {"counterparty_key": "telia"}),
      ("no lines", {"item_lines": None}),
      ("a line on no account", {"item_lines": ["62:25"]}),
      ("a foreign rate", {"item_lines": ["6212:19"]}),
      ("no 2440", {"line_accounts": ["2641", "6212"]}),
      ("reverse charge without a kind", {"vat_treatment": "reverse_charge"}),
      ("money in", {"direction": "in"}),
      ("no supplier", {"supplier_id": None}),
    ]
    for why, changed in wrong:
      async with refused(session) as refusal:
        await session.execute(text(insert), {**valid, **changed})
      assert "company_grants_shape_check" in refusal.message or "company_grants_line_accounts_check" in refusal.message, why
    # The unchanged row is accepted: what failed above was the one column.
    await session.execute(text(insert), valid)

  @CREATE
  async def test_accepts_the_new_type_and_writes_the_rule_in_its_shape(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    assert matches(await create_supplier_grant(session, w), {"ok": True, "version": 1})
    rows = await session.execute(
      text("""
        SELECT operation_type, counterparty_key, counterparty_label, direction, category, account_number, supplier_id, item_lines,
               line_accounts, vat_treatment, reverse_charge_kind, accepted_actor_type
          FROM company_grants WHERE company_id = :c
      """),
      {"c": w.company_id},
    )
    assert [dict(r) for r in rows.mappings()] == [
      {
        "operation_type": OPERATION,
        "counterparty_key": f"supplier:{w.supplier_id}",
        "counterparty_label": "Telia Sverige AB",
        "direction": "out",
        "category": None,
        "account_number": None,
        "supplier_id": w.supplier_id,
        "item_lines": ["6212:25"],
        "line_accounts": ["2440", "2641", "6212"],
        "vat_treatment": "standard_25",
        "reverse_charge_kind": None,
        "accepted_actor_type": "user",
      }
    ]

  async def test_lets_a_line_use_a_cost_account_or_oresavrundning_never_representation_a_balance_account_or_class_8(self) -> None:
    allowed = ["3740", "4010", "4535", "5410", "6069", "6080", "6212", "7629", "7640", "7999"]
    not_allowed = ["6070", "6071", "6072", "6079", "7630", "7631", "7632", "7639", "8000", "8410", "1220", "1790", "2440", "2990", "3001", "0000", "62", None]
    assert [a for a in (*allowed, *not_allowed) if grant_item_account_allowed(a)] == allowed


@CREATE
class TestTheDecision:
  async def test_accepts_a_supplier_rule_only_as_the_person_in_the_app(self, session: AsyncSession) -> None:
    # An owner's key, the OAuth connector, the in-app assistant, a service account and no actor are refused.
    w = await seed_world(session)
    for actor_type in ["api_key", "mcp_oauth", "agent_chat", "service_account", "cron", "system", "", None]:
      assert await create_supplier_grant(session, w, actor_type=actor_type) == {"ok": False, "code": "GRANT_NEEDS_PERSON"}, actor_type
    member = await insert_user(session)
    await insert_company_member(session, w.company_id, member, "member")
    assert await create_supplier_grant(session, w, decided_by=member) == {"ok": False, "code": "GRANT_ADMIN_REQUIRED"}
    assert await scalar(session, "SELECT count(*) FROM company_grants WHERE company_id = :c", c=w.company_id) == 0

  async def test_refuses_what_no_supplier_rule_may_say(self, session: AsyncSession) -> None:
    # An unknown supplier, a line no grant may book, an incomplete verifikat, a VAT treatment out of shape and an inactive
    # account.
    w, other = await seed_world(session), await seed_world(session)
    unknown = {"ok": False, "code": "GRANT_UNKNOWN_SUPPLIER"}
    assert await create_supplier_grant(session, w, supplier_id=None) == unknown
    assert await create_supplier_grant(session, w, supplier_id=other.supplier_id) == unknown
    # The slice 1 call names no supplier: it cannot create a supplier rule.
    assert await create_supplier_grant(session, w, supplier_id=None, item_lines=None, limit=500) == unknown

    async def expect_invalid(field: str, **opts: Any) -> None:
      result = await create_supplier_grant(session, w, **opts)
      assert matches(result, {"ok": False, "code": "GRANT_INVALID", "field": field}), (opts, result)

    await expect_invalid("counterparty_key", counterparty_key="telia")
    await expect_invalid("pattern", category="expense_software")
    await expect_invalid("pattern", account_number="6212")
    for item_lines in [[], None, ["6072:25"], ["1220:25"], ["2990:0"], ["8410:0"], ["6212:19"], ["6212"]]:
      await expect_invalid("item_lines", item_lines=item_lines, line_accounts=["1220", "2440", "2641", "2990", "6072", "6212", "8410"])
    await expect_invalid("line_accounts", line_accounts=["2641", "6212"])
    await expect_invalid("line_accounts", line_accounts=["2440", "2641"])
    await expect_invalid("vat_treatment", vat=None)
    await expect_invalid("vat_treatment", vat="reverse_charge")
    await expect_invalid("vat_treatment", kind="eu_services")
    assert await create_supplier_grant(session, w, item_lines=["5410:25"], line_accounts=["2440", "2641", "5410"]) == {
      "ok": False,
      "code": "GRANT_ACCOUNT_INACTIVE",
      "account_number": "5410",
    }
    assert await create_supplier_grant(session, w, scope="api_key", credential_id=uuid4()) == {"ok": False, "code": "GRANT_CREDENTIAL_UNKNOWN"}

  @CLAIM
  @COMPLETE
  @REVOKE
  async def test_creates_version_1_with_an_audit_row_a_second_decision_supersedes_it_and_a_revocation_answers_its_postings(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    first = await create_supplier_grant(session, w, limit=1000)
    second = await create_supplier_grant(session, w, limit=1500)
    assert matches(second, {"ok": True, "version": 2, "superseded_grant_id": first["grant_id"]})
    audit = (
      await session.execute(
        text("""
          SELECT action, new_state->>'supplier_id' AS supplier, new_state->'item_lines' AS lines
            FROM audit_log WHERE company_id = :c AND table_name = 'company_grants'
        """),
        {"c": w.company_id},
      )
    ).all()
    assert sorted(a.action for a in audit) == ["INSERT", "INSERT", "UPDATE"]
    assert all((a.supplier, a.lines) == (str(w.supplier_id), ["6212:25"]) for a in audit if a.action == "INSERT")

    inbox = await insert_inbox_item(session, w)
    op = await stage_invoice(session, w, inbox=inbox)
    claimed = await claim(session, op, w.api_key_id)
    assert claimed["matched"] is True
    entry = await post_registration(session, w)
    await complete_company_grant_use(session, claimed["use_id"], entry)
    supplier_invoice_id = await commit_operation(session, op, entry)
    revoked = await revoke_company_grant(session, w.company_id, second["grant_id"], w.user_id, "user", "anna@example.se")
    assert matches(revoked, {"ok": True, "unchanged": False, "operation_type": OPERATION, "postings_count": 1})
    [posting] = revoked["postings"]
    assert as_strings(posting, ("journal_entry_id", "inbox_item_id", "supplier_invoice_id")) == {
      "journal_entry_id": str(entry),
      "inbox_item_id": str(inbox.id),
      "supplier_invoice_id": str(supplier_invoice_id),
    }
    assert posting["amount_sek"] == 1249


# What the staging tool stages for a reference on one other invoice of the supplier.
REUSED = {
  "invoice": {"id": str(uuid4()), "supplier_invoice_number": "1001", "invoice_date": "2026-05-02", "total": 1249},
  "count": 1,
  "twin": False,
}
# What the filed-momsperiod note stages beside its text.
FILED_Q2 = {
  "tax_period": "2026-Q2",
  "period_start": "2026-04-01",
  "period_end": "2026-06-30",
  "filed_on": "2026-08-12",
  "rutor_change": {"ruta48": 249.8},
}


@CREATE
@CLAIM
class TestClaimASupplierInvoiceFromTheInboxExactMatchOnly:
  async def test_matches_an_exact_staging_records_a_claimed_use_on_the_inbox_item_and_leaves_the_operation_for_the_commit(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    grant = await create_supplier_grant(session, w)
    inbox = await insert_inbox_item(session, w)
    result = await claim(session, await stage_invoice(session, w, inbox=inbox), w.api_key_id)
    assert str(result["company_id"]) == str(w.company_id)
    assert matches(
      result,
      {
        "matched": True,
        "operation_type": OPERATION,
        "grant_id": grant["grant_id"],
        "grant_version": 1,
        "amount_sek": 1249,
        "counterparty_label": "Telia Sverige AB",
      },
    )
    row = (
      await session.execute(
        text("""
          SELECT u.status, u.amount_sek, u.entry_date, u.inbox_item_id, u.transaction_id, p.status AS op_status
            FROM company_grant_uses u JOIN pending_operations p ON p.id = u.pending_operation_id WHERE u.id = :id
        """),
        {"id": result["use_id"]},
      )
    ).one()
    assert tuple(row) == ("claimed", Decimal(1249), date(2026, 6, 1), inbox.id, None, "pending")
    # The same inbox item cannot be claimed twice while the first claim is live.
    await expect_refused(session, await stage_invoice(session, w, inbox=inbox), w.api_key_id, "inbox_item_already_claimed")

  async def test_matches_several_lines_on_the_same_accounts_and_rates_an_oresavrundning_line_included_when_the_rule_names_it(
    self, session: AsyncSession
  ) -> None:
    w = await seed_world(session)
    await create_supplier_grant(session, w, item_lines=["3740:0", "6211:25", "6212:25"], line_accounts=["2440", "2641", "3740", "6211", "6212"])
    rounding = {
      **lines(0)[0],
      "line_number": 4,
      "description": "Öresavrundning",
      "unit_price": Decimal("0.2"),
      "line_total": Decimal("0.2"),
      "account_number": "3740",
      "vat_rate": 0,
    }
    items = [*lines(625), *lines(500), *lines(124, "6211"), rounding]
    assert (await claim(session, await stage_invoice(session, w, items=items), w.api_key_id))["matched"] is True

  async def test_a_non_matching_staging_stays_pending(self, session: AsyncSession) -> None:
    # Another account, another VAT rate, an extra line, another treatment, another reverse-charge kind.
    w = await seed_world(session)
    await create_supplier_grant(session, w)
    k = w.api_key_id
    await expect_refused(session, await stage_invoice(session, w, items=lines(1249, "6540")), k, "pattern_mismatch")
    await expect_refused(session, await stage_invoice(session, w, items=lines(1120, "6212", "0.12")), k, "pattern_mismatch")
    extra = [*lines(), {**lines(125, "6211")[0], "line_number": 2}]
    await expect_refused(session, await stage_invoice(session, w, items=extra), k, "pattern_mismatch")
    await expect_refused(session, await stage_invoice(session, w, vat="reduced_12"), k, "pattern_mismatch")

    # Reverse charge: the rule pins the kind the supplier's type books.
    rc = await seed_world(session, supplier_type="eu_business")
    await create_supplier_grant(session, rc, **RC_RULE)
    items = lines(1000, "6540", "0")
    assert (await claim(session, await stage_invoice(session, rc, vat="reverse_charge", items=items), rc.api_key_id))["matched"] is True
    await session.execute(text("UPDATE suppliers SET supplier_type = 'non_eu_business' WHERE id = :id"), {"id": rc.supplier_id})
    await expect_refused(session, await stage_invoice(session, rc, vat="reverse_charge", items=items), rc.api_key_id, "pattern_mismatch")

  async def test_never_applies_to_another_supplier_or_to_one_the_company_does_not_have(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    await create_supplier_grant(session, w)
    other = await insert_supplier(session, w.seeded, name="Tele2 AB")
    await expect_refused(session, await stage_invoice(session, w, supplier_id=other), w.api_key_id, "no_grant_for_counterparty")
    named = await stage_invoice(session, w, params={"supplier_id": "Telia Sverige AB"})
    await expect_refused(session, named, w.api_key_id, "unknown_supplier")
    # A rule whose supplier is gone is inert.
    gone = await insert_supplier(session, w.seeded, name="Borta AB")
    assert (await create_supplier_grant(session, w, supplier_id=gone))["ok"] is True
    await session.execute(text("DELETE FROM suppliers WHERE id = :id"), {"id": gone})
    await expect_refused(session, await stage_invoice(session, w, supplier_id=gone), w.api_key_id, "unknown_supplier")

  @pytest.mark.parametrize(
    ("reason", "opts"),
    [
      ("register_booked", {"params": {"mode": "register_booked", "journal_entry_id": str(uuid4())}}),
      ("unsupported_params", {"params": {"rot_rut": {"kind": "rot"}}}),
      ("unsupported_params", {"items": [{**lines()[0], "accrual_period_start": "2026-06-01"}]}),
      ("foreign_currency", {"params": {"currency": "EUR"}}),
      ("foreign_currency", {"params": {"exchange_rate": 11.5}}),
      ("dimensions", {"params": {"default_dimensions": {"6": "P1"}}}),
      ("dimensions", {"items": [{**lines()[0], "dimensions": {"1": "KS01"}}]}),
      ("special_payroll_tax", {"items": [{**lines()[0], "apply_slp": True}]}),
      ("credit_note", {"params": {"total": -1249}}),
      ("credit_note", {"params": {"subtotal": -999.2}}),
      ("negative_line", {"items": [*lines(), {**lines(100)[0], "line_number": 2, "line_total": Decimal(-80), "vat_amount": Decimal(-20)}]}),
      ("payment_details", {"preview": {"invoice_account": "Bankgiro 123-4567", "current_supplier_account": "Bankgiro 765-4321"}}),
      ("payment_details", {"preview": {"supplier_payment_details_fill": {"bankgiro": "123-4567"}}}),
      ("payment_details", {"preview": {"compliance_warning": "Fakturan anger ett annat konto."}}),
      # The reference on another invoice of the supplier, and a filed momsdeklaration: each its own reason, whatever note
      # rides with it.
      (
        "payment_reference_reused",
        {"preview": {"payment_reference_reused": REUSED, "compliance_warning": "Referensen används redan på faktura 1001."}},
      ),
      (
        "filed_vat_period",
        {"preview": {"filed_vat_periods": [FILED_Q2], "compliance_warning": "Momsdeklarationen för 2026-Q2 är redan inlämnad."}},
      ),
      # Bank details are named before either, and a reused reference before a filed period.
      (
        "payment_details",
        {"preview": {"invoice_account": "Bankgiro 123-4567", "payment_reference_reused": REUSED, "filed_vat_periods": [FILED_Q2]}},
      ),
      ("payment_reference_reused", {"preview": {"payment_reference_reused": REUSED, "filed_vat_periods": [FILED_Q2]}}),
      ("preview_warning", {"preview": {"warning": "The extracted line amounts include VAT.", "line_amounts_interpreted_as": "gross"}}),
      ("preview_warning", {"preview": {"payable_recomputed": {"reason": "exempt"}}}),
      ("preview_warning", {"preview": {"foreign_vat_in_cost": {"amount": 12}}}),
      ("underlag_missing", {"params": {"document_id": None}}),
    ],
  )
  async def test_refuses_what_a_plain_registration_of_a_swedish_supplier_invoice_never_asks_for(
    self, session: AsyncSession, reason: str, opts: dict[str, Any]
  ) -> None:
    w = await seed_world(session)
    await create_supplier_grant(session, w)
    await expect_refused(session, await stage_invoice(session, w, **opts), w.api_key_id, reason)

  async def test_refuses_an_inbox_item_that_is_missing_a_credit_note_already_booked_without_its_document_or_a_number_already_registered(
    self, session: AsyncSession
  ) -> None:
    w = await seed_world(session)
    await create_supplier_grant(session, w)
    k = w.api_key_id
    await expect_refused(session, await stage_invoice(session, w, params={"inbox_item_id": str(uuid4())}), k, "inbox_item_not_found")
    credit_note = await insert_inbox_item(session, w, document_kind="credit_note")
    await expect_refused(session, await stage_invoice(session, w, inbox=credit_note), k, "credit_note")
    hinted = await insert_inbox_item(session, w, kind_hint="supplier_invoice", document_kind="credit_note")
    await expect_refused(session, await stage_invoice(session, w, inbox=hinted), k, "credit_note")

    booked = await insert_inbox_item(session, w)
    invoice_id = await scalar(
      session,
      """
      INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, total)
      VALUES (:u, :c, :s, 1, 'F-1001', '2026-05-01', '2026-06-01', 1249) RETURNING id
      """,
      u=w.user_id,
      c=w.company_id,
      s=w.supplier_id,
    )
    await session.execute(text("UPDATE invoice_inbox_items SET created_supplier_invoice_id = :si WHERE id = :id"), {"si": invoice_id, "id": booked.id})
    await expect_refused(session, await stage_invoice(session, w, inbox=booked), k, "inbox_item_already_booked")
    await expect_refused(session, await stage_invoice(session, w, params={"supplier_invoice_number": "F-1001"}), k, "duplicate_invoice_number")

    # The underlag: none on the item, another document than the staged one, or one not in the archive.
    bare = await insert_inbox_item(session, w, document_id=None)
    await expect_refused(session, await stage_invoice(session, w, inbox=bare, params={"document_id": str(uuid4())}), k, "underlag_missing")
    another = {"document_id": str(await insert_document(session, w.seeded, None))}
    await expect_refused(session, await stage_invoice(session, w, params=another), k, "underlag_missing")

  async def test_refuses_a_company_that_does_not_book_invoices_when_they_are_registered_and_a_staging_that_showed_no_verifikat(
    self, session: AsyncSession
  ) -> None:
    w = await seed_world(session)
    await create_supplier_grant(session, w)
    company = {"c": w.company_id}
    shown_none = await stage_invoice(session, w, preview={"will_post_journal_entry": False})
    await expect_refused(session, shown_none, w.api_key_id, "registration_not_booked")
    await session.execute(text("UPDATE company_settings SET defer_invoice_booking = true WHERE company_id = :c"), company)
    await expect_refused(session, await stage_invoice(session, w), w.api_key_id, "registration_not_booked")
    await session.execute(text("UPDATE company_settings SET defer_invoice_booking = false, accounting_method = 'cash' WHERE company_id = :c"), company)
    await expect_refused(session, await stage_invoice(session, w), w.api_key_id, "registration_not_booked")

  @pytest.mark.parametrize(
    "opts",
    [
      pytest.param({"preview": {"total": 1300}}, id="another total than the one shown"),
      pytest.param({"items": [{**lines()[0], "account_number": "62"}]}, id="no account"),
      pytest.param({"items": [{**lines()[0], "vat_rate": Decimal("0.19")}]}, id="a foreign rate"),
      pytest.param({"params": {"invoice_date": "2026-02-30"}}, id="no date"),
      pytest.param({"vat": "mixed"}, id="mixed treatments"),
      pytest.param({"params": {"items": []}}, id="no line at all"),
    ],
  )
  async def test_refuses_a_staging_it_cannot_read_exactly(self, session: AsyncSession, opts: dict[str, Any]) -> None:
    w = await seed_world(session)
    await create_supplier_grant(session, w)
    await expect_refused(session, await stage_invoice(session, w, **opts), w.api_key_id, "pattern_unreadable")

  async def test_an_amount_above_the_limit_stays_pending_and_the_key_ceiling_still_wins_over_a_higher_limit(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    await create_supplier_grant(session, w, limit=1000)
    await expect_refused(session, await stage_invoice(session, w), w.api_key_id, "above_limit")
    capped = await seed_world(session, key_limit=1000)
    await create_supplier_grant(session, capped, limit=5000)
    await expect_refused(session, await stage_invoice(session, capped), capped.api_key_id, "above_unattended_limit")

  @pytest.mark.needs_stub("api.agent.service.release_company_grant_use")
  async def test_the_monthly_limit_counts_committed_and_live_claimed_uses_of_the_invoice_month_and_not_released_ones(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    await create_supplier_grant(session, w, limit=1500, monthly=2000)
    first = await claim(session, await stage_invoice(session, w), w.api_key_id)
    assert first["matched"] is True
    await expect_refused(session, await stage_invoice(session, w, on="2026-06-20"), w.api_key_id, "above_monthly_limit")
    assert (await claim(session, await stage_invoice(session, w, on="2026-07-02"), w.api_key_id))["matched"] is True
    await release_company_grant_use(session, first["use_id"], "commit_refused")
    assert (await claim(session, await stage_invoice(session, w, on="2026-06-25"), w.api_key_id))["matched"] is True

  @REVOKE
  async def test_a_revoked_rule_stops_applying(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    grant = await create_supplier_grant(session, w)
    await create_supplier_grant(session, w, supplier_id=await insert_supplier(session, w.seeded, name="Tele2 AB"))
    await revoke_company_grant(session, w.company_id, grant["grant_id"], w.user_id)
    await expect_refused(session, await stage_invoice(session, w), w.api_key_id, "no_grant_for_counterparty")

  async def test_a_period_locked_invoice_date_stays_pending(self, session: AsyncSession) -> None:
    # Locked period, closed period, company lock date, no period.
    w = await seed_world(session)
    await create_supplier_grant(session, w)
    period, company = {"id": w.seeded.fiscal_period_id}, {"c": w.company_id}
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), period)
    await expect_refused(session, await stage_invoice(session, w), w.api_key_id, "period_locked")
    await session.execute(text("UPDATE fiscal_periods SET locked_at = NULL, is_closed = true, closed_at = now() WHERE id = :id"), period)
    await expect_refused(session, await stage_invoice(session, w), w.api_key_id, "period_locked")
    await session.execute(text("UPDATE fiscal_periods SET is_closed = false, closed_at = NULL WHERE id = :id"), period)
    await session.execute(text("UPDATE company_settings SET bookkeeping_locked_through = '2026-06-30' WHERE company_id = :c"), company)
    await expect_refused(session, await stage_invoice(session, w), w.api_key_id, "period_locked")
    await session.execute(text("UPDATE company_settings SET bookkeeping_locked_through = NULL WHERE company_id = :c"), company)
    await expect_refused(session, await stage_invoice(session, w, on="2027-02-01"), w.api_key_id, "period_locked")

  @pytest.mark.needs_stub("api.agent.service.set_company_grants_paused")
  async def test_the_kill_switch_stops_supplier_rules_too(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    await create_supplier_grant(session, w)
    async with as_user(session, w.user_id):
      assert matches(await set_company_grants_paused(session, w.company_id, True), {"ok": True, "paused": True})
    await expect_refused(session, await stage_invoice(session, w), w.api_key_id, "paused")

  async def test_never_applies_to_a_staging_by_anyone_but_this_live_key_of_a_writing_member_outside_a_batch(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    await create_supplier_grant(session, w)
    k = w.api_key_id
    for actor_type in ("user", "agent_chat"):
      await expect_refused(session, await stage_invoice(session, w, actor_type=actor_type, actor_id=None), k, "not_a_key_credential")
    await expect_refused(session, await stage_invoice(session, w, batch_id=uuid4()), k, "batch_staged")
    other_key = await insert_key(session, w.user_id, w.company_id)
    await expect_refused(session, await stage_invoice(session, w), other_key, "credential_mismatch")
    test_key = await insert_key(session, w.user_id, w.company_id, mode="test")
    await expect_refused(session, await stage_invoice(session, w, actor_id=test_key), test_key, "credential_not_live")
    member = {"c": w.company_id, "u": w.user_id}
    await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c AND user_id = :u"), member)
    await expect_refused(session, await stage_invoice(session, w), k, "credential_not_member")
    await session.execute(text("UPDATE company_members SET role = 'owner' WHERE company_id = :c AND user_id = :u"), member)
    await session.execute(text("UPDATE api_keys SET revoked_at = now() WHERE id = :k"), {"k": k})
    await expect_refused(session, await stage_invoice(session, w), k, "credential_revoked")

  async def test_a_rule_naming_a_service_account_applies_to_that_account_only(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    service_account_id = await scalar(
      session,
      "INSERT INTO service_accounts (company_id, name, sponsor_user_id, created_by) VALUES (:c, 'Bokföringsagent', :u, :u) RETURNING id",
      c=w.company_id,
      u=w.user_id,
    )
    account_key = await insert_key(session, w.user_id, w.company_id, service_account_id=service_account_id)
    await create_supplier_grant(session, w, scope="service_account", credential_id=service_account_id)
    await expect_refused(session, await stage_invoice(session, w), w.api_key_id, "credential_not_allowed")
    op = await stage_invoice(session, w, actor_type="service_account", actor_id=account_key)
    assert (await claim(session, op, account_key))["matched"] is True

  async def test_leaves_a_bank_line_rule_and_a_supplier_rule_apart(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    # Only a bank-line rule: a staged supplier invoice has no rule for its supplier.
    created = await create_company_grant(
      session,
      w.company_id,
      w.user_id,
      "user",
      None,
      None,
      "categorize_transaction",
      "telia sverige",
      "Telia",
      "out",
      "expense_telecom",
      "standard_25",
      None,
      "6212",
      ["1930", "2641", "6212"],
      5000,
      None,
      "any",
      None,
      {},
    )
    assert created["ok"] is True
    await expect_refused(session, await stage_invoice(session, w), w.api_key_id, "no_grant_for_counterparty")


@CREATE
@CLAIM
class TestAfterTheCommitTheRegistrationVerifikatAndTheReviewList:
  @COMPLETE
  @LIST
  async def test_verifies_the_posted_registration_against_the_rule_lists_it_with_its_invoice_and_flags_one_that_differs(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    await create_supplier_grant(session, w)
    op = await stage_invoice(session, w)
    claimed = await claim(session, op, w.api_key_id)
    entry = await post_registration(session, w)
    assert await complete_company_grant_use(session, claimed["use_id"], entry) == {"ok": True, "unchanged": False, "pattern_verified": True}
    supplier_invoice_id = await commit_operation(session, op, entry)
    async with as_user(session, w.user_id):
      [listed] = await list_company_grant_postings(session, w.company_id)
    assert listed["inbox_item_id"] is not None
    assert as_strings(
      listed,
      ("journal_entry_id", "operation_type", "item_lines", "supplier_invoice_id", "transaction_id", "account_number", "amount_sek", "pattern_verified"),
    ) == {
      "journal_entry_id": str(entry),
      "operation_type": OPERATION,
      "item_lines": ["6212:25"],
      "supplier_invoice_id": str(supplier_invoice_id),
      "transaction_id": None,
      "account_number": None,
      "amount_sek": 1249,
      "pattern_verified": True,
    }

    # Another cost account on the posted verifikat: flagged for review.
    second = await claim(session, await stage_invoice(session, w, on="2026-06-02"), w.api_key_id)
    other = await post_registration(session, w, account="6540", on=date(2026, 6, 2))
    flagged = await complete_company_grant_use(session, second["use_id"], other)
    assert (flagged["ok"], flagged["pattern_verified"]) == (True, False)

  @COMPLETE
  async def test_verifies_a_reverse_charge_registration_by_its_payable_not_by_its_debits(self, session: AsyncSession) -> None:
    w = await seed_world(session, supplier_type="eu_business")
    await create_supplier_grant(session, w, **RC_RULE)
    claimed = await claim(session, await stage_invoice(session, w, vat="reverse_charge", items=lines(1000, "6540", "0")), w.api_key_id)
    assert (claimed["matched"], claimed["amount_sek"]) == (True, 1000)
    entry = await insert_posted_journal_entry(
      session,
      w.seeded,
      voucher_number=1,
      source_type="supplier_invoice_registered",
      lines=(
        Line("6540", debit_amount=1000),
        Line("2645", debit_amount=250),
        Line("2614", credit_amount=250),
        Line("4535", debit_amount=1000),
        Line("4598", credit_amount=1000),
        Line("2440", credit_amount=1000),
      ),
    )
    assert await complete_company_grant_use(session, claimed["use_id"], entry) == {"ok": True, "unchanged": False, "pattern_verified": True}

  @LIST
  async def test_lists_a_committed_operation_whose_completion_never_arrived_by_its_registration_verifikat(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    await create_supplier_grant(session, w)
    op = await stage_invoice(session, w)
    claimed = await claim(session, op, w.api_key_id)
    entry = await post_registration(session, w)
    await commit_operation(session, op, entry, grant={"use_id": claimed["use_id"]})
    async with as_user(session, w.user_id):
      listed = await list_company_grant_postings(session, w.company_id)
    assert [as_strings(row, ("use_id", "journal_entry_id", "entry_status")) for row in listed] == [
      {"use_id": str(claimed["use_id"]), "journal_entry_id": str(entry), "entry_status": "posted"}
    ]
