"""Ports of src/app/api/arkiv/agreements/__tests__/{route,route-many-agreements}.test.ts and agreements/[id]/__tests__/route.test.ts."""

from datetime import date, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.arkiv import endpoints, repository
from api.common.dates import add_months_iso
from api.tests.arkiv.conftest import break_table, insert, insert_agreement, insert_agreement_deadline, insert_fact, insert_obligation, insert_party, post_entry
from api.tests.documents.conftest import insert_doc
from api.tests.fixtures.pg import Seeded, insert_transaction, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _today(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(endpoints, "today_iso_stockholm", lambda: "2026-09-15")


class TestList:
  async def test_is_404_outside_the_rollout(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    assert (await client.get("/arkiv/agreements")).status_code == 404

  async def test_returns_an_empty_list_without_further_reads(
    self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # A manual agreement and another company's are not the archive's.
    await insert_agreement(session, brain, None, origin="manual")
    other = await seed_company(session)
    await insert_agreement(session, other, await insert_doc(session, other))
    monkeypatch.delattr(repository, "live_obligations")
    res = await client.get("/arkiv/agreements")
    assert (res.status_code, res.json()) == (200, {"data": []})

  async def test_joins_the_counterparty_the_next_payment_the_deadlines_and_the_source_page_onto_each_agreement(
    self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession
  ) -> None:
    party = await insert_party(session, brain, "Fastighets AB Kvarnen")
    lease, loan_file = await insert_doc(session, brain), await insert_doc(session, brain, file_name="lan.pdf")
    rental = await insert_agreement(
      session,
      brain,
      lease,
      counterparty_party_id=party,
      counterparty_name="Kvarnen",
      amount=12500,
      period="monthly",
      starts_on="2026-01-01",
      ends_on="2028-12-31",
      sources={"landlord_name": {"page": 1}, "monthly_rent": {"page": 2}},
    )
    loan = await insert_agreement(session, brain, loan_file, kind="loan", title="Lån 4711", counterparty_name="Banken AB")
    for due_on, status in (
      ("2026-08-01", "missed"),
      ("2026-09-01", "matched"),
      ("2026-09-20", "waived"),
      ("2026-10-01", "expected"),
      ("2026-11-01", "expected"),
    ):
      await insert_obligation(session, brain, rental, due_on, status)
    # A waived payment is nobody's next payment.
    await insert_obligation(session, brain, loan, "2026-10-01", "waived")
    await insert_agreement_deadline(session, brain, f"agreement:{rental}:notice", "Sista dag att säga upp", "2028-03-31")
    await insert_agreement_deadline(session, brain, f"agreement:{rental}:end", "löper ut", "2028-12-31")
    await insert(
      session,
      "arkiv_findings",
      company_id=brain.company_id,
      kind="agreement_duplicate",
      key="agreement_duplicate:x",
      severity="warning",
      subject_kind="agreement",
      detail={"agreement_ids": [str(rental), str(uuid4())]},
    )

    res = await client.get("/arkiv/agreements")
    assert res.status_code == 200
    assert res.json()["data"] == [
      {
        "id": str(rental),
        "kind": "rental",
        "title": "Hyresavtal Vasagatan 12",
        "status": "active",
        "counterparty": {"party_id": str(party), "name": "Fastighets AB Kvarnen"},
        "amount": 12500,
        "currency": "SEK",
        "period": "monthly",
        "starts_on": "2026-01-01",
        "ends_on": "2028-12-31",
        "next_payment": {"due_on": "2026-10-01", "amount": 12500, "currency": "SEK", "status": "expected", "kind": "payment"},
        "notice_deadline": {"due_date": "2028-03-31", "title": "Sista dag att säga upp"},
        "end_deadline": {"due_date": "2028-12-31", "title": "löper ut"},
        "source": {"document_id": str(lease), "file_name": "hyresavtal.pdf", "page": 2},
        "duplicate": True,
      },
      {
        "id": str(loan),
        "kind": "loan",
        "title": "Lån 4711",
        "status": "active",
        "counterparty": {"party_id": None, "name": "Banken AB"},
        "amount": None,
        "currency": "SEK",
        "period": None,
        "starts_on": None,
        "ends_on": None,
        "next_payment": None,
        "notice_deadline": None,
        "end_deadline": None,
        "source": {"document_id": str(loan_file), "file_name": "lan.pdf", "page": None},
        "duplicate": False,
      },
    ]

  async def test_shows_the_latest_missed_payment_when_nothing_is_expected_ahead(self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession) -> None:
    agreement = await insert_agreement(session, brain, await insert_doc(session, brain), kind="subscription", title="Abonnemang X")
    await insert_obligation(session, brain, agreement, "2026-07-10", "missed")
    await insert_obligation(session, brain, agreement, "2026-08-10", "missed")
    await insert_obligation(session, brain, agreement, "2026-10-10", "matched")
    next_payment = (await client.get("/arkiv/agreements")).json()["data"][0]["next_payment"]
    assert (next_payment["status"], next_payment["due_on"]) == ("missed", "2026-08-10")


async def book(session: AsyncSession, tenant: Seeded, count: int) -> list[dict[str, Any]]:
  """`count` monthly agreements, two to a counterparty and each read from its own document (source_document_id is unique; the TS
  double shared one between two), with an obligation a month from July 2025 to March 2027: matched before today, expected after it.
  Every tenth missed July and August 2026 and has nothing ahead. Answers what the page says of each, in the list's order."""
  owner = {"company_id": tenant.company_id, "user_id": tenant.user_id}
  paid_by = await insert_transaction(session, tenant.company_id, tenant.user_id)
  parties, documents, agreements, obligations, expected = [], [], [], [], []
  for n in range(1, count + 1):
    if n % 2:
      parties.append({"id": uuid4(), **owner, "name": f"Hyresvärd {len(parties) + 1}"})
    document, agreement, day = uuid4(), uuid4(), 1 + n % 28
    documents.append({"id": document, **owner, "name": f"avtal-{n}.pdf", "sha": f"{n:064x}"})
    ends_on = date(2028, 1, 1) + timedelta(days=n)
    agreements.append(
      {"id": agreement, "company_id": tenant.company_id, "title": f"Avtal {n}", "party": parties[-1]["id"], "ends_on": ends_on, "document": document}
    )
    for m in range(21):
      due = add_months_iso(f"2025-07-{day:02}", m)
      status = "matched" if due < "2026-09-15" else "expected"
      if n % 10 == 0:
        status = "waived" if status == "expected" else "missed" if due[:7] in ("2026-07", "2026-08") else "matched"
      obligations.append(
        {
          "company_id": tenant.company_id,
          "agreement": agreement,
          "due": date.fromisoformat(due),
          "status": status,
          "paid_by": paid_by if status == "matched" else None,
        }
      )
    due_on, status = (f"2026-08-{day:02}", "missed") if n % 10 == 0 else (f"2026-{'09' if day >= 15 else '10'}-{day:02}", "expected")
    expected.append(
      {
        "id": str(agreement),
        "counterparty": {"party_id": str(parties[-1]["id"]), "name": parties[-1]["name"]},
        "source": {"document_id": str(document), "file_name": f"avtal-{n}.pdf", "page": 1},
        "next_payment": {"due_on": due_on, "amount": 1000, "currency": "SEK", "status": status, "kind": "payment"},
      }
    )
  for sql, values in (
    ("INSERT INTO parties (id, company_id, user_id, display_name) VALUES (:id, :company_id, :user_id, :name)", parties),
    (
      """INSERT INTO document_attachments (id, company_id, user_id, storage_path, file_name, mime_type, file_size_bytes, sha256_hash)
         VALUES (:id, :company_id, :user_id, :name, :name, 'application/pdf', 1, :sha)""",
      documents,
    ),
    (
      """INSERT INTO agreements (id, company_id, kind, title, counterparty_party_id, amount, period, starts_on, ends_on, source_document_id, sources)
         VALUES (:id, :company_id, 'rental', :title, :party, 1000, 'monthly', '2026-01-01', :ends_on, :document, '{"monthly_rent": {"page": 1}}')""",
      agreements,
    ),
    (
      """INSERT INTO agreement_obligations (company_id, agreement_id, kind, due_on, amount, status, transaction_id)
         VALUES (:company_id, :agreement, 'payment', :due, 1000, :status, :paid_by)""",
      obligations,
    ),
  ):
    await session.execute(text(sql), values)
  return expected


class TestManyAgreements:
  async def test_lists_500_agreements_with_their_counterparty_their_file_and_their_next_payment(
    self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession
  ) -> None:
    expected = await book(session, brain, 500)
    res = await client.get("/arkiv/agreements")
    assert res.status_code == 200
    assert [{k: a[k] for k in expected[0]} for a in res.json()["data"]] == expected

  @pytest.mark.parametrize("table", ["agreement_obligations", "parties", "document_attachments", "deadlines", "arkiv_findings"])
  async def test_answers_500_not_a_partial_list_when_a_read_fails(self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession, table: str) -> None:
    await insert_agreement(session, brain, await insert_doc(session, brain), counterparty_party_id=await insert_party(session, brain, "Kvarnen"))
    await break_table(session, table)
    res = await client.get("/arkiv/agreements")
    assert res.status_code == 500
    assert isinstance(res.json()["error"], str)
    assert table not in res.text


class TestAgreement:
  async def test_is_404_when_the_agreement_is_not_the_companys(self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession) -> None:
    other = await seed_company(session)
    foreign = await insert_agreement(session, other, await insert_doc(session, other))
    assert (await client.get(f"/arkiv/agreements/{foreign}")).status_code == 404

  async def test_is_404_outside_the_rollout(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    own = await insert_agreement(session, tenant, await insert_doc(session, tenant))
    assert (await client.get(f"/arkiv/agreements/{own}")).status_code == 404

  async def test_assembles_facts_history_payments_dates_documents_and_the_source_excerpt(
    self, client: httpx.AsyncClient, brain: Seeded, session: AsyncSession
  ) -> None:
    party = await insert_party(session, brain, "Fastighets AB Kvarnen")
    entry = await post_entry(session, brain, 1)
    lease = await insert_doc(session, brain)
    addendum = await insert_doc(session, brain, file_name="tillagg.pdf", journal_entry_id=entry)
    agreement = await insert_agreement(
      session,
      brain,
      lease,
      counterparty_party_id=party,
      counterparty_name="Kvarnen",
      amount=12500,
      period="monthly",
      starts_on="2026-01-01",
      ends_on="2028-12-31",
      sources={"landlord_name": {"page": 1}, "monthly_rent": {"page": 2, "quote": "Hyran uppgår till"}, "notice_months": {"page": 3}},
    )
    subject = {"subject_kind": "agreement", "subject_id": agreement, "source_document_id": lease}
    old = await insert_fact(session, brain, "amount", "12000", **subject, sys_from="2026-08-01T00:00:00Z", sys_to="2026-09-15T00:00:00Z")
    live = await insert_fact(
      session,
      brain,
      "amount",
      "12500",
      **subject,
      sys_from="2026-09-15T00:00:00Z",
      supersedes_id=old,
      sources=[{"document_id": str(lease), "page": 2, "quote": "Hyran"}],
    )
    await insert_obligation(session, brain, agreement, "2024-12-01", "matched")
    due = await insert_obligation(session, brain, agreement, "2026-10-01", "expected")
    deadline = await insert_agreement_deadline(session, brain, f"agreement:{agreement}:notice", "Sista dag att säga upp", "2028-03-31")
    await insert_agreement_deadline(session, brain, f"agreement:{uuid4()}:notice", "Ett annat avtals", "2028-03-31")
    await insert(
      session,
      "document_links",
      company_id=brain.company_id,
      document_id=addendum,
      target_kind="agreement",
      agreement_id=agreement,
      basis="proven",
      method="person",
    )
    asset = await _asset(session, brain, "Kontorsmöbler")
    await insert(
      session, "document_links", company_id=brain.company_id, document_id=addendum, target_kind="asset", asset_id=asset, basis="proven", method="person"
    )

    res = await client.get(f"/arkiv/agreements/{agreement}")
    assert res.status_code == 200
    view = res.json()["data"]
    assert {k: view[k] for k in ("title", "counterparty", "amount", "verifikat_count", "assets")} == {
      "title": "Hyresavtal Vasagatan 12",
      "counterparty": {"party_id": str(party), "name": "Fastighets AB Kvarnen"},
      "amount": 12500,
      "verifikat_count": 1,
      "assets": [{"asset_id": str(asset), "label": "Kontorsmöbler"}],
    }
    assert view["source"] == {"document_id": str(lease), "file_name": "hyresavtal.pdf", "page": 2, "field": "monthly_rent", "quote": "Hyran uppgår till"}
    [fact] = view["facts"]
    assert (fact["fact_id"], fact["label"], fact["source"]) == (str(live), "Belopp per period", {"document_id": str(lease), "page": 2, "quote": "Hyran"})
    assert [f["fact_id"] for f in view["history"]] == [str(old)]
    assert view["obligations"] == [
      {
        "id": str(due),
        "kind": "payment",
        "due_on": "2026-10-01",
        "amount": 12500,
        "currency": "SEK",
        "estimate": False,
        "status": "expected",
        "direction": "out",
        "transaction_id": None,
      }
    ]
    assert view["deadlines"] == [{"id": str(deadline), "title": "Sista dag att säga upp", "due_date": "2028-03-31", "status": "upcoming", "page": 3}]
    assert view["documents"] == [
      {"document_id": str(lease), "file_name": "hyresavtal.pdf", "basis": "proven", "method": "derived"},
      {"document_id": str(addendum), "file_name": "tillagg.pdf", "basis": "proven", "method": "person"},
    ]


async def _asset(session: AsyncSession, tenant: Seeded, name: str) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO assets (user_id, company_id, name, category, acquisition_date, acquisition_cost, useful_life_months, bas_asset_account,
                            bas_accumulated_account, bas_expense_account)
        VALUES (:u, :c, :n, 'computer', '2026-01-01', 12000, 36, '1220', '1229', '7832') RETURNING id
      """),
      {"u": tenant.user_id, "c": tenant.company_id, "n": name},
    )
  ).scalar_one()
