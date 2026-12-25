"""Port of tests/pg/supplier-invoice-attest-policy.pg.test.ts (migration 20261014220000): the attest policy, the attest
trail and the attest mail's links as the database holds them.

RLS and the grants of Supabase's roles are gone (PLAN 4.1 step 4). Who reads and writes is asked of what replaced them:
the settings routes for the policy, a company's scope for the rows, and the source for the statements no role had (an
update or delete of the trail, a delete of the policy). A caller without a login is refused at the route.
"""

from hashlib import sha256
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.base import Model
from api.models.purchasing import SupplierInvoiceAttestation, SupplierInvoiceAttestLink
from api.models.tenancy import CompanyAttestPolicy
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, scalar, seed_company, set_active_company
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.attest_world import Doors, World, add_policy, registered_invoice, seed_world
from api.tests.purchasing.si_fakes import rows
from api.tests.purchasing.table_writers import table_writers
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

POLICY = "/supplier-invoices/attest-policy"


async def count_in_scope(session: AsyncSession, model: type[Model], user_id: UUID | str, company_id: UUID) -> int:
  async with company_scope(session, UUID(str(user_id)), company_id):
    return (await session.execute(select(func.count()).select_from(model))).scalar_one()


def policy_body(w: World, **overrides: Any) -> dict[str, Any]:
  return {"enabled": True, "threshold_amount": 5000, "mode": "any", "attesters": [w.cilla], "preparer_may_attest": False, **overrides}


class TestMembersReadThePolicyAndOwnersAndAdminsWriteIt:
  async def test_lets_every_member_read_the_policy_and_only_an_owner_or_admin_save_it(self, doors: Doors, session: AsyncSession) -> None:
    w = await seed_world(session)
    admin = await insert_user(session)
    await insert_company_member(session, w.company_id, admin, "admin")
    await set_active_company(session, admin, w.company_id)
    stored = "SELECT count(*) FROM company_attest_policies WHERE company_id = :c"

    # A member cannot create one; an owner does.
    assert (await doors.request(w.cilla, "PUT", POLICY, json=policy_body(w))).status_code == 403
    assert await scalar(session, stored, c=w.company_id) == 0
    created = await doors.request(w.owner, "PUT", POLICY, json=policy_body(w))
    assert created.status_code == 200, created.text

    for reader in (w.cilla, w.vera):
      read = await doors.request(reader, "GET", POLICY)
      assert (read.status_code, read.json()["data"]["policy"]["threshold_amount"], read.json()["data"]["can_edit"]) == (200, 5000, False)
    assert (await doors.request(w.cilla, "PUT", POLICY, json=policy_body(w, enabled=False))).status_code == 403
    assert (await doors.request(str(admin), "PUT", POLICY, json=policy_body(w, mode="all"))).status_code == 200
    [row] = await rows(session, "SELECT enabled, mode, updated_by FROM company_attest_policies WHERE company_id = :c", c=w.company_id)
    assert row == {"enabled": True, "mode": "all", "updated_by": admin}

    # Nobody deletes one: the policy is saved with one upsert, by the attest service alone.
    assert table_writers("company_attest_policies", "CompanyAttestPolicy") == {("supplier_invoices/attest_service.py", "INSERT INTO")}

  async def test_hides_a_companys_policy_from_another_company_and_from_a_caller_without_a_login(self, doors: Doors, session: AsyncSession) -> None:
    w, other = await seed_world(session), await seed_world(session)
    await add_policy(session, w, threshold=5000)
    assert await count_in_scope(session, CompanyAttestPolicy, w.cilla, w.company_id) == 1
    # In their own company, and naming this one.
    assert await count_in_scope(session, CompanyAttestPolicy, other.owner, other.company_id) == 0
    assert await count_in_scope(session, CompanyAttestPolicy, other.owner, w.company_id) == 0
    theirs = (await doors.request(other.owner, "GET", POLICY)).json()["data"]["policy"]
    assert (theirs["enabled"], theirs["attesters"]) == (False, [])
    assert (await anonymous(doors.app, "GET", POLICY)).status_code == 401

  async def test_needs_an_attester_when_on_a_known_mode_a_non_negative_threshold_and_no_null_attester(self, session: AsyncSession) -> None:
    async def insert(columns: str, values: str) -> None:
      s = await seed_company(session)
      await session.execute(text(f"INSERT INTO company_attest_policies (company_id, {columns}) VALUES (:c, {values})"), {"c": s.company_id})

    for columns, values in (
      ("enabled, attesters", "true, '{}'::uuid[]"),
      ("mode", "'some'"),
      ("threshold_amount", "-1"),
      ("attesters", "ARRAY[gen_random_uuid(), NULL]::uuid[]"),
    ):
      async with refused(session, "check constraint") as refusal:
        await insert(columns, values)
      assert refusal.sqlstate == "23514", columns
    await insert("enabled, attesters", "false, '{}'::uuid[]")


class TestTheTrailIsAppendOnlyAndTheServerWritesIt:
  async def test_lets_members_read_the_trail_and_the_attest_service_only_add_to_it(self, doors: Doors, session: AsyncSession) -> None:
    w = await seed_world(session)
    invoice_id = await registered_invoice(session, w, 10000)
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_attestations (company_id, supplier_invoice_id, user_id, decision, comment, source)
        VALUES (:c, :id, :u, 'rejected', 'Fel belopp', 'email_link')
      """),
      {"c": w.company_id, "id": invoice_id, "u": w.owner},
    )
    url = f"/supplier-invoices/{invoice_id}/attestations"
    read = await doors.request(w.vera, "GET", url)
    assert read.status_code == 200, read.text
    assert [(row["decision"], row["comment"]) for row in read.json()["data"]["attestations"]] == [("rejected", "Fel belopp")]
    assert await count_in_scope(session, SupplierInvoiceAttestation, w.vera, w.company_id) == 1
    other = await seed_company(session)
    assert await count_in_scope(session, SupplierInvoiceAttestation, other.user_id, other.company_id) == 0
    assert (await anonymous(doors.app, "GET", url)).status_code == 401

    # No session writes the trail, and nothing updates or deletes a decision.
    assert (await doors.request(w.owner, "POST", url, json={"decision": "approved"})).status_code == 405
    writers = table_writers("supplier_invoice_attestations", "SupplierInvoiceAttestation")
    assert writers == {("supplier_invoices/attest_service.py", "INSERT INTO")}

  async def test_takes_only_approved_or_rejected_a_known_source_and_a_short_comment(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    invoice_id = await registered_invoice(session, w, 10000)

    async def insert(decision: str, source: str, comment: str | None = None) -> None:
      await session.execute(
        text("""
          INSERT INTO supplier_invoice_attestations (company_id, supplier_invoice_id, user_id, decision, source, comment)
          VALUES (:c, :id, :u, :decision, :source, :comment)
        """),
        {"c": w.company_id, "id": invoice_id, "u": w.owner, "decision": decision, "source": source, "comment": comment},
      )

    for bad in (("maybe", "app"), ("approved", "fax"), ("approved", "app", "x" * 1001)):
      async with refused(session, "check constraint"):
        await insert(*bad)
    await insert("approved", "mcp", "x" * 1000)


class TestTheLinksAreTheServersCredentials:
  async def test_keeps_the_links_from_every_door_defaults_to_7_days_and_holds_one_open_link_per_attester_and_invoice(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    invoice_id = await registered_invoice(session, w, 10000)

    async def insert(token_hash: str | None = None) -> UUID:
      return await scalar(
        session,
        """INSERT INTO supplier_invoice_attest_links (company_id, supplier_invoice_id, attester_user_id, token_hash)
           VALUES (:c, :id, :u, :hash) RETURNING id""",
        c=w.company_id,
        id=invoice_id,
        u=w.owner,
        hash=token_hash or sha256(str(uuid4()).encode()).hexdigest(),
      )

    first = await insert()
    async with refused(session) as second:
      await insert()
    assert second.sqlstate == "23505"
    await session.execute(text("UPDATE supplier_invoice_attest_links SET consumed_at = now() WHERE id = :id"), {"id": first})
    await insert()

    days = "SELECT extract(epoch FROM (expires_at - created_at)) / 86400 FROM supplier_invoice_attest_links WHERE id = :id"
    assert round(await scalar(session, days, id=first)) == 7

    # Only the module that mints and resolves the links, the service that closes them, and the attest mail touch them.
    assert table_writers("supplier_invoice_attest_links", "SupplierInvoiceAttestLink") == {
      ("supplier_invoices/attest_links.py", "INSERT INTO"),
      ("supplier_invoices/attest_links.py", "UPDATE"),
      ("supplier_invoices/attest_service.py", "UPDATE"),
    }
    assert await count_in_scope(session, SupplierInvoiceAttestLink, w.owner, w.company_id) == 2
    other = await seed_company(session)
    assert await count_in_scope(session, SupplierInvoiceAttestLink, other.user_id, other.company_id) == 0

    # The token itself is never stored.
    async with refused(session, "check constraint"):
      await insert("clear-token")


class TestApprovedByAndTheMailSwitch:
  async def test_records_who_attested_and_defaults_the_attest_mail_to_on(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    invoice_id = await registered_invoice(session, w, 10000)
    await session.execute(
      text("UPDATE supplier_invoices SET approved_at = now(), approved_by = :u, status = 'approved' WHERE id = :id"), {"id": invoice_id, "u": w.owner}
    )
    assert str(await scalar(session, "SELECT approved_by FROM supplier_invoices WHERE id = :id", id=invoice_id)) == w.owner

    someone = await insert_user(session)
    async with as_user(session, someone):
      await session.execute(text("INSERT INTO notification_settings (user_id) VALUES (:u)"), {"u": someone})
    assert await scalar(session, "SELECT attest_request_email_enabled FROM notification_settings WHERE user_id = :u", u=someone) is True
