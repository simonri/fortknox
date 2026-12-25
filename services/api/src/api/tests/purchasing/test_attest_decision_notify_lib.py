"""Port of src/lib/supplier-invoices/__tests__/attest-decision-notify.test.ts (13): who is told what the attester decided
(ported early by purchasing.delta.02).

The policy, the invoices, the members, the byrå team and the profiles are rows; sendAttestDecisionMail and
getBaseUrlForCompany are faked, as the TS mocked them. A failed read is read_rows raising for one table.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.supplier_invoices import attest_audience, attest_decision_notify, attest_policy_read
from api.supplier_invoices.attest_decision_notify import (
  AttestDecisionBatch,
  AttestDecisionNotice,
  AttestDecisionNotifyResult,
  decision_recipients,
  notify_attest_decisions,
  notify_attest_decisions_safely,
)
from api.tests.banking.categorize_fakes import set_settings
from api.tests.fixtures.pg import insert_user
from api.tests.purchasing.si_fakes import add_attest_policy, add_member, insert_si, insert_supplier, put
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ATTESTED = {"status": "approved", "approved_at": "2026-10-31T10:00:00Z"}


class Sent(list[dict[str, Any]]):
  """The mails sent, in order."""


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> Sent:
  mails = Sent()

  async def send(**kwargs: Any) -> bool:
    mails.append(kwargs)
    return True

  async def base_url(*_args: Any) -> str:
    return "https://byra.accounted.se/"

  monkeypatch.setattr(attest_decision_notify, "send_attest_decision_mail", send)
  monkeypatch.setattr(attest_decision_notify, "get_base_url_for_company", base_url)
  return mails


class Company:
  """Alex (the user) registers and owns the company, Kim (other_user) attests."""

  def __init__(self, session: AsyncSession, id_: UUID, alex: User, kim: User) -> None:
    self.session, self.id, self.alex, self.kim = session, id_, alex, kim

  async def invoice(self, number: str, supplier: str = "Möbelfirman AB", registrant: UUID | None = None, **columns: Any) -> str:
    supplier_id = await insert_supplier(self.session, self.id, self.alex.id, supplier_id=str(uuid4()), name=supplier)
    return await insert_si(self.session, self.id, registrant or self.alex.id, supplier_id=supplier_id, supplier_invoice_number=number, **columns)

  async def notify(self, *decisions: AttestDecisionNotice) -> AttestDecisionNotifyResult:
    return await notify_attest_decisions(self.session, self.id, str(self.kim.id), decisions)


@pytest_asyncio.fixture
async def books(session: AsyncSession, company: UUID, user: User, other_user: User) -> Company:
  await add_member(session, company, other_user, "admin")
  await add_attest_policy(session, company, [other_user])
  await set_settings(session, company, accounting_method="accrual")
  await session.execute(text("UPDATE companies SET name = 'Kundbolaget AB' WHERE id = :c"), {"c": company})
  await session.execute(text("UPDATE profiles SET full_name = 'Kim' WHERE id = :k"), {"k": other_user.id})
  return Company(session, company, user, other_user)


def approved(invoice_id: str) -> AttestDecisionNotice:
  return AttestDecisionNotice(invoice_id, "approved")


def rejected(invoice_id: str, comment: str | None = None) -> AttestDecisionNotice:
  return AttestDecisionNotice(invoice_id, "rejected", comment)


def fail_reads_of(monkeypatch: pytest.MonkeyPatch, table: str) -> None:
  real = attest_policy_read.read_rows

  async def read(session: AsyncSession, sql: str, params: dict[str, Any]) -> Any:
    if f" {table} " in f"{sql} ":
      raise RuntimeError(f"{table} unavailable")
    return await real(session, sql, params)

  for module in (attest_policy_read, attest_audience, attest_decision_notify):
    monkeypatch.setattr(module, "read_rows", read)


@pytest.mark.asyncio
class TestNotifyAttestDecisions:
  async def test_tells_the_registrant_in_one_mail_about_every_invoice_decided_in_one_go(self, books: Company, sent: Sent) -> None:
    mf1 = await books.invoice("F-mf-1", total=29625, **ATTESTED)
    mf2 = await books.invoice("F-mf-2", total=24375, **ATTESTED)
    kb = await books.invoice("F-kb", "Konsultbolaget AB", total=11250)
    assert await books.notify(approved(mf1), approved(mf2), rejected(kb, "Inte beställt")) == AttestDecisionNotifyResult(1, 0)
    [mail] = sent
    data = mail["data"]
    assert mail["email"] == books.alex.email
    assert (data.company_name, data.attester_name, data.reason) == ("Kundbolaget AB", "Kim", "registrant")
    assert data.list_url == "https://byra.accounted.se/supplier-invoices?tab=to_pay"
    assert [(i.supplier_name, i.total, i.decision, i.comment) for i in data.invoices] == [
      ("Möbelfirman AB", 29625, "approved", None),
      ("Möbelfirman AB", 24375, "approved", None),
      ("Konsultbolaget AB", 11250, "rejected", "Inte beställt"),
    ]

  async def test_a_rejection_alone_points_at_the_invoices_still_waiting(self, books: Company, sent: Sent) -> None:
    await books.notify(rejected(await books.invoice("F-kb")))
    assert sent[0]["data"].list_url == "https://byra.accounted.se/supplier-invoices?tab=registered"

  async def test_tells_nobody_without_a_governing_policy(self, books: Company, sent: Sent, session: AsyncSession) -> None:
    mf1 = await books.invoice("F-mf-1", **ATTESTED)
    await session.execute(text("UPDATE company_attest_policies SET enabled = false"))
    assert await books.notify(approved(mf1)) == AttestDecisionNotifyResult(0, 0)
    await session.execute(text("UPDATE company_attest_policies SET enabled = true"))
    await set_settings(session, books.id, accounting_method="cash")
    await books.notify(approved(mf1))
    await set_settings(session, books.id, accounting_method="accrual")
    await books.notify(approved(await books.invoice("F-K", is_credit_note=True, **{**ATTESTED, "status": "credited", "remaining_amount": 0})))
    assert sent == []

  async def test_tells_nobody_about_their_own_decision(self, books: Company, sent: Sent) -> None:
    assert await books.notify(approved(await books.invoice("F-1", registrant=books.kim.id, **ATTESTED))) == AttestDecisionNotifyResult(0, 0)
    assert sent == []

  async def test_falls_back_to_the_byras_owners_and_admins_when_the_registrant_has_left(self, books: Company, sent: Sent, session: AsyncSession) -> None:
    robin, gone = await insert_user(session), await insert_user(session)
    await put(session, "profiles", {"id": robin, "email": "robin@byra.example", "full_name": "Robin"})
    await put(session, "company_members", {"company_id": books.id, "user_id": robin, "role": "admin"})
    await put_on_byra_team(session, books, [books.alex.id, robin])
    result = await books.notify(approved(await books.invoice("F-1", registrant=gone, **ATTESTED)))
    assert result.mailed == 2
    # Kim is an admin too, but they decided: never told about their own answer.
    assert sorted(mail["email"] for mail in sent) == sorted([books.alex.email, "robin@byra.example"])
    assert sent[0]["data"].reason == "fallback"

  async def test_raises_on_a_failed_read_and_the_services_call_swallows_it(self, books: Company, sent: Sent, monkeypatch: pytest.MonkeyPatch) -> None:
    mf1 = await books.invoice("F-mf-1", **ATTESTED)
    fail_reads_of(monkeypatch, "supplier_invoices")
    with pytest.raises(RuntimeError):
      await books.notify(approved(mf1))
    await notify_attest_decisions_safely(books.session, books.id, str(books.kim.id), [approved(mf1)])
    assert sent == []

  @pytest.mark.parametrize("table", ["company_settings", "companies", "teams", "team_members"])
  async def test_sends_nothing_on_any_failed_read(self, books: Company, sent: Sent, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, table: str) -> None:
    # The registrant has left, so the byrå team decides who hears it.
    mf1 = await books.invoice("F-mf-1", registrant=await insert_user(session), **ATTESTED)
    fail_reads_of(monkeypatch, table)
    with pytest.raises(RuntimeError):
      await books.notify(approved(mf1))
    await notify_attest_decisions_safely(session, books.id, str(books.kim.id), [approved(mf1)])
    assert sent == []

  async def test_tells_nobody_about_an_approval_that_did_not_complete_the_attest(self, books: Company, sent: Sent) -> None:
    assert await books.notify(approved(await books.invoice("F-1"))) == AttestDecisionNotifyResult(0, 0)
    assert sent == []


async def put_on_byra_team(session: AsyncSession, books: Company, members: list[UUID]) -> None:
  team = (
    await session.execute(text("INSERT INTO teams (name, created_by, kind) VALUES ('Byrån', :u, 'byra') RETURNING id"), {"u": books.alex.id})
  ).scalar_one()
  for member in members:
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'admin') ON CONFLICT DO NOTHING"), {"t": team, "u": member})
  await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"t": team, "c": books.id})


@pytest.mark.asyncio
class TestAttestDecisionBatch:
  async def test_sends_one_mail_per_company_and_attester_for_every_decision_added_once(self, books: Company, sent: Sent) -> None:
    batch, kim = AttestDecisionBatch(), str(books.kim.id)
    batch.add(books.id, kim, approved(await books.invoice("F-1", **ATTESTED)))
    batch.add(books.id, kim, approved(await books.invoice("F-2", **ATTESTED)))
    batch.add(books.id, kim, rejected(await books.invoice("F-3"), "Inte beställt"))
    assert batch.size == 3
    await batch.flush(books.session)
    assert [len(mail["data"].invoices) for mail in sent] == [3]
    # Flushed: a second flush sends nothing again.
    await batch.flush(books.session)
    assert len(sent) == 1
    assert batch.size == 0

  async def test_keeps_attesters_apart_and_never_raises(self, books: Company, sent: Sent, monkeypatch: pytest.MonkeyPatch) -> None:
    robin = str(await insert_user(books.session))
    mf1 = await books.invoice("F-1", **ATTESTED)
    batch = AttestDecisionBatch()
    batch.add(books.id, str(books.kim.id), approved(mf1))
    batch.add(books.id, robin, rejected(await books.invoice("F-2")))
    await batch.flush(books.session)
    assert len(sent) == 2

    fail_reads_of(monkeypatch, "supplier_invoices")
    failing = AttestDecisionBatch()
    failing.add(books.id, str(books.kim.id), approved(mf1))
    await failing.flush(books.session)
    assert len(sent) == 2


class TestDecisionRecipients:
  WRITERS = {"alex": "owner", "robin": "admin", "anna": "member", "kim": "admin"}

  def told(self, registrant: str, reachable: set[str] | None = None, byra_team: set[str] | None = None) -> tuple[list[str], str]:
    return decision_recipients(
      registrant_id=registrant, attester_id="kim", writers=self.WRITERS, reachable=reachable or set(self.WRITERS), byra_team=byra_team or set()
    )

  def test_is_the_registrant_while_they_keep_the_books_and_have_an_address(self) -> None:
    assert self.told("anna") == (["anna"], "registrant")

  def test_falls_back_to_owners_and_admins_the_byras_when_there_is_one_never_the_attester(self) -> None:
    assert self.told("gone", byra_team={"alex"}) == (["alex"], "fallback")
    assert self.told("gone") == (["alex", "robin"], "fallback")
    # A registrant without an address is no better than one who left.
    assert self.told("anna", reachable={"alex"})[0] == ["alex"]

  def test_is_nobody_when_the_attester_registered_it(self) -> None:
    assert self.told("kim")[0] == []
