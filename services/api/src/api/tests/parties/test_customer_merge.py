"""The customer merge (crm#1398, crm#1299):

- src/lib/customers/__tests__/merge-customers.test.ts (11 cases): TestMergeCustomerCards, TestUndo
- src/app/api/customers/merge/__tests__/route.test.ts (10 cases): TestMergeRoute, TestUndoRoute

The TS suites queued the RPCs' answers; here the ported RPCs run on real Postgres, so "calls only the preview" is that
nothing changed. The RPCs' further refusals (role, archived survivor, blocked and expired undo) are in TestRpcRefusals.
"""

from collections.abc import Callable
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext
from api.customers import merge as merge_module
from api.customers.merge import (
  CustomerMergeResultSchema,
  CustomerMergeUndoResultSchema,
  MergeCustomersSchema,
  merge_customer_cards,
  merge_customers,
  undo_customer_card_merge,
  undo_customer_merge,
)
from api.customers.protect_personal_number import encrypt_customer_personal_number
from api.models.user import User
from api.tests.parties.conftest import anonymous, as_viewer, insert_customer, insert_row, refuse, row
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# Skatteverket's published test personnummer, never invented ones.
PERSON = "195001182046"
OTHER_PERSON = "201212121212"

NONE_MOVED = {"invoices": 0, "sales_orders": 0, "recurring_invoice_schedules": 0, "deadlines": 0}


async def insert_invoice(session: AsyncSession, company: UUID, user: User, customer: UUID, number: str | None = None, status: str = "draft") -> UUID:
  return await insert_row(
    session,
    "invoices",
    {
      "company_id": company,
      "user_id": user.id,
      "customer_id": customer,
      "invoice_number": number,
      "status": status,
      "invoice_date": date(2026, 10, 1),
      "due_date": date(2026, 10, 31),
    },
  )


async def insert_deadline(session: AsyncSession, company: UUID, user: User, customer: UUID) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO deadlines (company_id, user_id, customer_id, title, due_date, deadline_type)
        VALUES (:c, :u, :cust, 'Ring', CURRENT_DATE, 'other') RETURNING id
      """),
      {"c": company, "u": user.id, "cust": customer},
    )
  ).scalar_one()


@pytest.fixture
def ctx(session: AsyncSession, company: UUID, user: User) -> OperationContext:
  return OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger())


@pytest.fixture
def synced(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """The customers whose drafts were re-derived."""
  calls: list[str] = []

  async def sync(_session: Any, _company_id: Any, customer_id: Any) -> int:
    calls.append(str(customer_id))
    return 0

  monkeypatch.setattr(merge_module.invoices, "sync_draft_vat_headers_for_customer", sync)
  return calls


def body(survivor: UUID, *merged: UUID) -> dict[str, Any]:
  return {"survivor_customer_id": str(survivor), "merged_customer_ids": [str(m) for m in merged]}


async def merges(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text("SELECT * FROM customer_merges WHERE company_id = :c"), {"c": company})).mappings()]


class TestMergeCustomerCards:
  async def test_previews_and_writes_nothing(self, ctx: OperationContext, session: AsyncSession, company: UUID, user: User, synced: list[str]) -> None:
    survivor = await insert_customer(session, company, user.id, name="Kunden AB", customer_number="120")
    duplicate = await insert_customer(session, company, user.id, name="Kunden AB", customer_number="121")
    invoice = await insert_invoice(session, company, user, duplicate)

    outcome = await merge_customer_cards(ctx, body(survivor, duplicate, duplicate), dry_run=True)

    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview == {
      "survivor": {"customer_id": str(survivor), "name": "Kunden AB", "customer_number": "120"},
      "merged": [
        {
          "customer_id": str(duplicate),
          "name": "Kunden AB",
          "customer_number": "121",
          "merge_id": None,
          "was_archived": False,
          **NONE_MOVED,
          "invoices": 1,
          "source_records": 0,
        }
      ],
      "totals": {**NONE_MOVED, "invoices": 1},
    }
    assert await merges(session, company) == []
    assert (await row(session, "invoices", invoice))["customer_id"] == duplicate
    assert synced == []

  async def test_merges_and_answers_what_moved(self, ctx: OperationContext, session: AsyncSession, company: UUID, user: User, synced: list[str]) -> None:
    survivor = await insert_customer(session, company, user.id, name="Kunden AB")
    duplicate = await insert_customer(session, company, user.id, name="Kunden AB")
    draft = await insert_invoice(session, company, user, duplicate)
    issued = await insert_invoice(session, company, user, duplicate, "F-1", "sent")
    deadline = await insert_deadline(session, company, user, duplicate)
    untouched = await insert_customer(session, company, user.id, name="Annan AB")
    other_invoice = await insert_invoice(session, company, user, untouched)

    outcome = await merge_customer_cards(ctx, body(survivor, duplicate), dry_run=False)

    assert outcome.ok, outcome
    assert not outcome.dry_run
    [recorded] = await merges(session, company)
    assert outcome.data["merged"][0] == {
      "customer_id": str(duplicate),
      "name": "Kunden AB",
      "customer_number": None,
      "merge_id": str(recorded["id"]),
      "was_archived": False,
      **NONE_MOVED,
      "invoices": 2,
      "deadlines": 1,
      "source_records": 0,
    }
    assert outcome.data["totals"] == {**NONE_MOVED, "invoices": 2, "deadlines": 1}
    for table, moved in (("invoices", draft), ("invoices", issued), ("deadlines", deadline)):
      assert (await row(session, table, moved))["customer_id"] == survivor
    assert (await row(session, "invoices", other_invoice))["customer_id"] == untouched
    assert (await row(session, "customers", duplicate))["archived_at"] is not None
    assert (await row(session, "customers", survivor))["archived_at"] is None
    assert (recorded["user_id"], recorded["survivor_id"], recorded["merged_id"], recorded["merged_archived_at"]) == (user.id, survivor, duplicate, None)
    assert recorded["moved"] == {
      "invoices": sorted([str(draft), str(issued)]),
      "sales_orders": [],
      "recurring_invoice_schedules": [],
      "deadlines": [str(deadline)],
      "migration_source_records": [],
    }
    # The moved drafts take the survivor's VAT header (#3481).
    assert synced == [str(survivor)]

  async def test_re_derives_no_drafts_when_the_merge_moved_no_invoices(
    self, ctx: OperationContext, session: AsyncSession, company: UUID, user: User, synced: list[str]
  ) -> None:
    survivor, duplicate = [await insert_customer(session, company, user.id) for _ in range(2)]
    assert (await merge_customer_cards(ctx, body(survivor, duplicate), dry_run=False)).ok
    assert synced == []

  async def test_refuses_the_survivor_among_the_merged_before_asking_the_database(self, ctx: OperationContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(merge_module, "customer_merge_preview", None)
    survivor = uuid4()
    outcome = await merge_customer_cards(ctx, body(survivor, survivor), dry_run=True)
    assert (outcome.ok, outcome.code, outcome.details["reason"]) == (False, "VALIDATION_ERROR", "survivor_in_merged")

  # The second: an id in upper case names the same card.
  @pytest.mark.parametrize("written", [str, lambda i: str(i).upper()])
  async def test_refuses_two_cards_with_different_personnummer_two_people(
    self, ctx: OperationContext, session: AsyncSession, company: UUID, user: User, written: Callable[[UUID], str]
  ) -> None:
    survivor = await insert_customer(session, company, user.id, customer_type="individual", personal_number=encrypt_customer_personal_number(PERSON))
    duplicate = await insert_customer(session, company, user.id, customer_type="individual", personal_number=encrypt_customer_personal_number(OTHER_PERSON))
    outcome = await merge_customer_cards(ctx, {"survivor_customer_id": written(survivor), "merged_customer_ids": [written(duplicate)]}, dry_run=False)
    assert (outcome.code, outcome.details) == ("CUSTOMER_MERGE_IDENTITY_CONFLICT", {"customer_id": str(duplicate), "field": "personal_number"})
    assert await merges(session, company) == []

  # The third: a value that cannot be decrypted says nothing either way.
  @pytest.mark.parametrize("stored", [encrypt_customer_personal_number, lambda _: None, lambda _: "00" * 41])
  async def test_merges_two_cards_with_the_same_personnummer_in_different_written_forms_and_one_without(
    self, ctx: OperationContext, session: AsyncSession, company: UUID, user: User, stored: Callable[[str], str | None]
  ) -> None:
    survivor = await insert_customer(session, company, user.id, customer_type="individual", personal_number=encrypt_customer_personal_number("19500118-2046"))
    duplicate = await insert_customer(session, company, user.id, customer_type="individual", personal_number=stored("500118-2046"))
    assert (await merge_customer_cards(ctx, body(survivor, duplicate), dry_run=False)).ok

  @pytest.mark.parametrize(("field", "kept", "folded"), [("org_number", "556677-8899", "559999-8899"), ("vat_number", "SE556677889901", "SE 5599998899 01")])
  async def test_passes_the_database_refusal_on_with_its_code_and_details(
    self, ctx: OperationContext, session: AsyncSession, company: UUID, user: User, field: str, kept: str, folded: str
  ) -> None:
    survivor = await insert_customer(session, company, user.id, **{field: kept})
    duplicate = await insert_customer(session, company, user.id, **{field: folded})
    outcome = await merge_customer_cards(ctx, body(survivor, duplicate), dry_run=False)
    assert (outcome.ok, outcome.code, outcome.details) == (
      False,
      "CUSTOMER_MERGE_IDENTITY_CONFLICT",
      {"customer_id": str(duplicate), "field": field},
    )

  async def test_throws_on_a_database_error_instead_of_reporting_a_merge(self, ctx: OperationContext, session: AsyncSession, company: UUID, user: User) -> None:
    survivor, duplicate = [await insert_customer(session, company, user.id) for _ in range(2)]
    invoice = await insert_invoice(session, company, user, duplicate)
    await refuse(session, "customer_merges", message="deadlock detected")
    with pytest.raises(RuntimeError, match="merge_customers failed: deadlock detected"):
      await merge_customer_cards(ctx, body(survivor, duplicate), dry_run=False)
    # Whole or not at all.
    assert (await row(session, "invoices", invoice))["customer_id"] == duplicate


class TestAnswerSchemas:
  """The declared outputs of the customers.merge and customers.merge.undo operations."""

  async def test_the_preview_merge_and_undo_answers_are_exactly_the_declared_ones(
    self, ctx: OperationContext, session: AsyncSession, company: UUID, user: User
  ) -> None:
    survivor, duplicate = [await insert_customer(session, company, user.id) for _ in range(2)]
    preview = (await merge_customer_cards(ctx, body(survivor, duplicate), dry_run=True)).preview
    merged = (await merge_customer_cards(ctx, body(survivor, duplicate), dry_run=False)).data
    undone = (await undo_customer_card_merge(ctx, merged["merged"][0]["merge_id"])).data
    for schema, answer in ((CustomerMergeResultSchema, preview), (CustomerMergeResultSchema, merged), (CustomerMergeUndoResultSchema, undone)):
      assert schema.model_validate(answer, strict=True).model_dump() == answer

  async def test_the_input_fields_keep_their_descriptions(self) -> None:
    fields = MergeCustomersSchema.model_fields
    assert fields["survivor_customer_id"].description == "The customer card that stays (gnubok_list_customers). Nothing on it changes."
    assert (fields["merged_customer_ids"].description or "").startswith("The duplicate cards. Their invoices, orders,")


class TestUndo:
  async def test_undoes_the_merge(self, ctx: OperationContext, session: AsyncSession, company: UUID, user: User, synced: list[str]) -> None:
    survivor, duplicate, elsewhere = [await insert_customer(session, company, user.id) for _ in range(3)]
    invoice, moved_on = [await insert_invoice(session, company, user, duplicate) for _ in range(2)]
    own = await insert_invoice(session, company, user, survivor)
    deadline = await insert_deadline(session, company, user, duplicate)
    merge_id = (await merge_customer_cards(ctx, body(survivor, duplicate), dry_run=False)).data["merged"][0]["merge_id"]
    await session.execute(text("UPDATE invoices SET customer_id = :e WHERE id = :i"), {"e": elsewhere, "i": moved_on})
    synced.clear()

    outcome = await undo_customer_card_merge(ctx, merge_id)

    assert outcome.data == {
      "merge_id": merge_id,
      "survivor_customer_id": str(survivor),
      "restored_customer_id": str(duplicate),
      "restored": {**NONE_MOVED, "invoices": 1, "deadlines": 1, "source_records": 0},
    }
    assert (await row(session, "invoices", invoice))["customer_id"] == duplicate
    assert (await row(session, "deadlines", deadline))["customer_id"] == duplicate
    # A row moved on since stays where it was put; the survivor keeps its own.
    assert (await row(session, "invoices", moved_on))["customer_id"] == elsewhere
    assert (await row(session, "invoices", own))["customer_id"] == survivor
    assert (await row(session, "customers", duplicate))["archived_at"] is None
    [recorded] = await merges(session, company)
    assert (recorded["undone_at"] is not None, recorded["undone_by"]) == (True, user.id)
    # The drafts moved back follow the restored card's VAT header (#3481).
    assert synced == [str(duplicate)]

    assert (await undo_customer_card_merge(ctx, merge_id)).code == "CUSTOMER_MERGE_ALREADY_UNDONE"

  async def test_dry_runs_on_the_merge_row_alone_and_refuses_one_already_undone(
    self, ctx: OperationContext, session: AsyncSession, company: UUID, user: User
  ) -> None:
    survivor, duplicate = [await insert_customer(session, company, user.id) for _ in range(2)]
    merge_id = (await merge_customer_cards(ctx, body(survivor, duplicate), dry_run=False)).data["merged"][0]["merge_id"]
    await session.execute(text("UPDATE customer_merges SET undone_at = now(), undone_by = user_id"))
    outcome = await undo_customer_card_merge(ctx, merge_id, dry_run=True)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "CUSTOMER_MERGE_ALREADY_UNDONE", {"merge_id": merge_id})
    assert (await undo_customer_card_merge(ctx, str(uuid4()), dry_run=True)).code == "CUSTOMER_MERGE_NOT_FOUND"
    await session.execute(text("UPDATE customer_merges SET undone_at = NULL, undone_by = NULL, created_at = now() - interval '31 days'"))
    assert (await undo_customer_card_merge(ctx, merge_id, dry_run=True)).code == "CUSTOMER_MERGE_UNDO_EXPIRED"
    assert (await undo_customer_card_merge(ctx, merge_id)).code == "CUSTOMER_MERGE_UNDO_EXPIRED"

  async def test_dry_runs_a_live_merge_into_a_preview(self, ctx: OperationContext, session: AsyncSession, company: UUID, user: User) -> None:
    survivor, duplicate = [await insert_customer(session, company, user.id) for _ in range(2)]
    merge_id = (await merge_customer_cards(ctx, body(survivor, duplicate), dry_run=False)).data["merged"][0]["merge_id"]
    outcome = await undo_customer_card_merge(ctx, merge_id, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview == {"merge_id": merge_id, "survivor_customer_id": str(survivor), "restored_customer_id": str(duplicate)}
    assert (await row(session, "customers", duplicate))["archived_at"] is not None


class TestRpcRefusals:
  @pytest.mark.parametrize("role", ["viewer", "invoicer"])
  async def test_a_viewer_and_an_invoicer_may_not_merge(self, session: AsyncSession, company: UUID, user: User, role: str) -> None:
    survivor, duplicate = [await insert_customer(session, company, user.id) for _ in range(2)]
    await session.execute(text("UPDATE company_members SET role = :r WHERE company_id = :c AND user_id = :u"), {"r": role, "c": company, "u": user.id})
    refused = {"ok": False, "code": "CUSTOMER_MERGE_FORBIDDEN"}
    assert await merge_customers(session, company, survivor, [duplicate], user.id) == refused
    assert await undo_customer_merge(session, company, uuid4(), user.id) == refused

  async def test_refuses_an_archived_survivor_an_unknown_card_and_too_many(self, session: AsyncSession, company: UUID, user: User) -> None:
    survivor, duplicate = [await insert_customer(session, company, user.id) for _ in range(2)]
    unknown = uuid4()
    assert await merge_customers(session, company, survivor, [duplicate, unknown], user.id) == {
      "ok": False,
      "code": "CUSTOMER_NOT_FOUND",
      "details": {"customer_ids": [str(unknown)]},
    }
    for ids in ([], [uuid4() for _ in range(51)]):
      assert (await merge_customers(session, company, survivor, ids, user.id))["details"] == {"field": "merged_customer_ids", "reason": "between_1_and_50"}
    await session.execute(text("UPDATE customers SET archived_at = now() WHERE id = :i"), {"i": survivor})
    assert (await merge_customers(session, company, survivor, [duplicate], user.id))["code"] == "CUSTOMER_MERGE_SURVIVOR_ARCHIVED"

  async def test_an_undo_waits_for_the_survivors_own_later_merge(self, session: AsyncSession, company: UUID, user: User) -> None:
    final, survivor, duplicate = [await insert_customer(session, company, user.id) for _ in range(3)]
    first = (await merge_customers(session, company, survivor, [duplicate], user.id))["merged"][0]["merge_id"]
    await merge_customers(session, company, final, [survivor], user.id)
    assert await undo_customer_merge(session, company, first, user.id) == {
      "ok": False,
      "code": "CUSTOMER_MERGE_UNDO_BLOCKED",
      "details": {"merge_id": first, "customer_id": str(survivor)},
    }


class TestMergeRoute:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, company: UUID) -> None:
    assert (await anonymous(app, "POST", "/customers/merge", json=body(uuid4(), uuid4()))).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await as_viewer(session, company, user)
    assert (await client.post("/customers/merge", json=body(uuid4(), uuid4()))).status_code == 403

  async def test_returns_400_for_a_body_without_merged_customers(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/customers/merge", json=body(uuid4()))).status_code == 400

  async def test_returns_404_when_a_card_is_not_the_companys(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    survivor = await insert_customer(session, company, user.id)
    res = await client.post("/customers/merge", json=body(survivor, uuid4()))
    assert (res.status_code, res.json()["error"]["code"]) == (404, "CUSTOMER_NOT_FOUND")

  async def test_returns_409_with_a_swedish_message_for_two_different_legal_persons(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    survivor = await insert_customer(session, company, user.id, org_number="5566778899")
    duplicate = await insert_customer(session, company, user.id, org_number="5599998899")
    res = await client.post("/customers/merge", json=body(survivor, duplicate))
    assert (res.status_code, res.json()["error"]["code"]) == (409, "CUSTOMER_MERGE_IDENTITY_CONFLICT")
    assert "olika kunder" in res.json()["error"]["message"]

  async def test_answers_the_preview_for_dry_run_and_writes_nothing(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    survivor, duplicate = [await insert_customer(session, company, user.id) for _ in range(2)]
    await insert_invoice(session, company, user, duplicate)
    res = await client.post("/customers/merge", json={**body(survivor, duplicate), "dry_run": True})
    assert res.status_code == 200
    assert (res.json()["dry_run"], res.json()["data"]["totals"]["invoices"]) == (True, 1)
    assert await merges(session, company) == []

  async def test_merges_and_answers_what_moved(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    survivor, duplicate = [await insert_customer(session, company, user.id) for _ in range(2)]
    res = await client.post("/customers/merge", json=body(survivor, duplicate))
    [recorded] = await merges(session, company)
    assert (res.status_code, res.json()["dry_run"], recorded["user_id"]) == (200, False, user.id)
    assert res.json()["data"]["survivor"]["customer_id"] == str(survivor)
    assert res.json()["data"]["merged"][0]["merge_id"] == str(recorded["id"])


class TestUndoRoute:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, company: UUID) -> None:
    assert (await anonymous(app, "POST", "/customers/merge/undo", json={"merge_id": str(uuid4())})).status_code == 401

  async def test_returns_400_for_a_merge_id_that_is_not_a_uuid(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/customers/merge/undo", json={"merge_id": "nope"})).status_code == 400

  async def test_returns_404_for_a_merge_of_another_company(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    other = await make_company(session, user)
    cards = [await insert_customer(session, other, user.id) for _ in range(2)]
    theirs = (await merge_customers(session, other, cards[0], [cards[1]], user.id))["merged"][0]["merge_id"]
    await session.execute(text("UPDATE user_preferences SET active_company_id = :c WHERE user_id = :u"), {"c": company, "u": user.id})
    res = await client.post("/customers/merge/undo", json={"merge_id": theirs})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "CUSTOMER_MERGE_NOT_FOUND")

  async def test_undoes_the_merge(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    survivor, duplicate = [await insert_customer(session, company, user.id) for _ in range(2)]
    await insert_invoice(session, company, user, duplicate)
    merge_id = (await client.post("/customers/merge", json=body(survivor, duplicate))).json()["data"]["merged"][0]["merge_id"]
    res = await client.post("/customers/merge/undo", json={"merge_id": merge_id})
    assert res.status_code == 200
    assert res.json() == {
      "data": {
        "merge_id": merge_id,
        "survivor_customer_id": str(survivor),
        "restored_customer_id": str(duplicate),
        "restored": {**NONE_MOVED, "invoices": 1, "source_records": 0},
      }
    }
