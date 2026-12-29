"""Port of src/lib/commitments/__tests__/services.test.ts (16), on real rows, with the updates, the reads and the årsredovisning texts it
left to the callers. Arkiv's writers of the expected payments and the dates are replaced until arkiv lands."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.arkiv import service as arkiv
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.corporate.commitments.agreements import create_agreement, end_agreement, list_agreements, list_obligations, refresh_manual_agreements, update_agreement
from api.corporate.commitments.disclosures import load_register_note_texts
from api.corporate.commitments.group_links import create_group_link, list_group_links, update_group_link
from api.corporate.commitments.securities import create_security, list_securities, update_security
from api.models.user import User
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.corporate.conftest import outside_the_rollout, refused
from api.tests.fixtures.pg import as_user, insert_company, insert_user, scalar
from api.tests.tenancy.conftest import make_company, new_team
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TODAY = "2026-10-29"
UNKNOWN = "11111111-1111-4111-8111-111111111111"
RENT: dict[str, Any] = {
  "kind": "rental",
  "title": "Hyresavtal kontor",
  "counterparty_name": "Fastighets AB Kvarnen",
  "starts_on": "2026-01-01",
  "ends_on": "2028-12-31",
  "notice_months": 9,
  "amount": 12500,
  "period": "monthly",
}


def missing(field: str) -> OperationOutcome:
  return refused("COMMITMENTS_REFERENCE_NOT_FOUND", details={"field": field})


class Synced:
  """What reached arkiv's writers: the drafts of each agreement, in the order they were written."""

  def __init__(self) -> None:
    self.obligations: list[tuple[str, list[Any]]] = []
    self.deadlines: list[tuple[str, list[Any], list[str], str | None]] = []

  async def sync_obligations(self, _session: Any, _company_id: UUID, agreement_id: str, drafts: list[Any], _today: str) -> int:
    self.obligations.append((agreement_id, drafts))
    return len(drafts)

  async def sync_agreement_deadlines(
    self,
    _session: Any,
    _company_id: UUID,
    agreement_id: str,
    deadlines: list[Any],
    _today: str,
    *,
    document_id: str | None,
    note_for: Callable[[Any], str],
  ) -> int:
    self.deadlines.append((agreement_id, deadlines, [note_for(d) for d in deadlines], document_id))
    return len(deadlines)


@pytest.fixture
def synced(monkeypatch: pytest.MonkeyPatch) -> Synced:
  fake = Synced()
  monkeypatch.setattr(arkiv, "sync_obligations", fake.sync_obligations)
  monkeypatch.setattr(arkiv, "sync_agreement_deadlines", fake.sync_agreement_deadlines)
  return fake


@pytest.fixture
def ctx(session: AsyncSession, company: UUID, user: User) -> OperationContext:
  return OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger())


async def rows(ctx: OperationContext, columns: str, table: str) -> list[Any]:
  statement = text(f"SELECT {columns} FROM {table} WHERE company_id = :c")
  return [tuple(row) for row in await ctx.session.execute(statement, {"c": ctx.company_id})]


async def stored(ctx: OperationContext, **columns: Any) -> str:
  """An agreement written past the services."""
  document = await scalar(ctx.session, _DOCUMENT, c=ctx.company_id, u=ctx.user_id) if columns.get("origin") == "derived" else None
  values = {"title": "Hyresavtal kontor", "origin": "manual", "amount": 12500, "period": "monthly", "ends_on": "2028-12-31", **columns}
  sql = """
    INSERT INTO agreements (company_id, kind, title, origin, status, amount, period, starts_on, ends_on, source_document_id)
    VALUES (:c, 'rental', :title, :origin, :status, :amount, :period, '2026-01-01', CAST(CAST(:ends_on AS text) AS date), :document) RETURNING id
  """
  return str(await scalar(ctx.session, sql, c=ctx.company_id, document=document, **{"status": "active", **values}))


_DOCUMENT = """
  INSERT INTO document_attachments (company_id, user_id, storage_path, file_name, mime_type, file_size_bytes, sha256_hash)
  VALUES (:c, :u, 'x/avtal.pdf', 'avtal.pdf', 'application/pdf', 1, repeat('a', 64)) RETURNING id
"""


async def obligation(ctx: OperationContext, agreement_id: str, due_on: str, status: str = "expected") -> None:
  sql = """
    INSERT INTO agreement_obligations (company_id, agreement_id, kind, due_on, amount, status)
    VALUES (:c, :a, 'payment', CAST(CAST(:d AS text) AS date), 12500, :s) RETURNING id
  """
  await scalar(ctx.session, sql, c=ctx.company_id, a=UUID(agreement_id), d=due_on, s=status)


async def deadline(ctx: OperationContext, source_key: str, *, done: bool = False) -> None:
  sql = """
    INSERT INTO deadlines (company_id, title, due_date, deadline_type, source, source_key, is_completed)
    VALUES (:c, 'Löper ut', '2028-12-31', 'other', 'system', :k, :done) RETURNING id
  """
  await scalar(ctx.session, sql, c=ctx.company_id, k=source_key, done=done)


class TestTheRolloutGate:
  async def test_refuses_every_read_and_write_outside_the_rollout_without_reading_anything(self, monkeypatch: pytest.MonkeyPatch) -> None:
    outside_the_rollout(monkeypatch)
    no_session: Any = None
    ctx = OperationContext(session=no_session, company_id=uuid4(), user_id=uuid4(), log=structlog.get_logger())
    outcomes = [
      await list_agreements(ctx),
      await list_obligations(ctx),
      await create_agreement(ctx, {"kind": "rental", "title": "X"}, dry_run=True),
      await update_agreement(ctx, UNKNOWN, {}, dry_run=True),
      await end_agreement(ctx, UNKNOWN, {}, dry_run=True),
      await list_securities(ctx),
      await create_security(ctx, {"kind": "borgen", "description": "X", "amount": 1}, dry_run=True),
      await update_security(ctx, UNKNOWN, {}, dry_run=True),
      await list_group_links(ctx),
      await create_group_link(ctx, {"relation": "parent", "counterparty_name": "X"}, dry_run=True),
      await update_group_link(ctx, UNKNOWN, {}, dry_run=True),
    ]
    assert outcomes == [refused("COMMITMENTS_UNAVAILABLE")] * len(outcomes)
    assert await load_register_note_texts(no_session, ctx.company_id, "2026-12-31") is None


class TestCreateAgreement:
  async def test_previews_the_agreement_its_expected_payments_and_its_dates_on_a_dry_run_writing_nothing(self, ctx: OperationContext) -> None:
    outcome = await create_agreement(ctx, {**RENT, "notes": ""}, dry_run=True, today=TODAY)
    assert outcome.ok
    assert outcome.dry_run
    assert len(outcome.preview["expected_payments"]) == 14
    assert outcome.preview["expected_payments"][0] == {"due_on": "2026-09-01", "amount": 12500, "currency": "SEK", "direction": "out"}
    assert [d["key"] for d in outcome.preview["dates"]] == ["notice", "end"]
    assert outcome.preview["agreement"] == {**RENT, "notes": None, "origin": "manual", "status": "active"}
    assert await rows(ctx, "id", "agreements") == []

  async def test_writes_a_manual_row_with_who_registered_it_then_its_payments_and_its_dates(self, ctx: OperationContext, synced: Synced) -> None:
    outcome = await create_agreement(ctx, RENT, dry_run=False, today=TODAY)
    assert outcome.ok
    assert outcome.created
    agreement_id = outcome.data["agreement_id"]
    assert (outcome.data["origin"], outcome.data["amount"], outcome.data["currency"]) == ("manual", 12500, "SEK")
    columns = "origin, status, created_by, source_document_id, amount, period"
    assert await rows(ctx, columns, "agreements") == [("manual", "active", ctx.user_id, None, 12500, "monthly")]
    ((written_to, payments),) = synced.obligations
    assert (written_to, len(payments), {p.direction for p in payments}) == (agreement_id, 14, {"out"})
    ((dated, dates, notes, document_id),) = synced.deadlines
    assert (dated, [d.key for d in dates], document_id) == (agreement_id, ["notice", "end"], None)
    assert notes[1] == "Från avtalet Hyresavtal kontor i Avtal och åtaganden. Datumet räknas fram från ends_on."

  @pytest.mark.needs_stub("api.arkiv.service.sync_obligations")
  async def test_writes_the_payments_and_the_dates_in_viktiga_datum(self, ctx: OperationContext) -> None:
    outcome = await create_agreement(ctx, RENT, dry_run=False, today=TODAY)
    assert outcome.data["next_payment"]["due_on"] == "2026-11-01"
    assert outcome.data["notice_deadline"]["due_date"] == "2028-03-31"
    assert await rows(ctx, "direction", "agreement_obligations") == [("out",)] * 14
    dates = await rows(ctx, "source_key, source_document_id", "deadlines")
    prefix = f"agreement:{outcome.data['agreement_id']}"
    assert sorted(dates) == [(f"{prefix}:end", None), (f"{prefix}:notice", None)]

  async def test_refuses_a_counterparty_that_is_not_the_companys(self, ctx: OperationContext, session: AsyncSession, user: User) -> None:
    other = await make_company(session, user)
    sql = "INSERT INTO parties (company_id, user_id, display_name, kind) VALUES (:c, :u, 'Banken', 'company') RETURNING id"
    theirs = str(await scalar(session, sql, c=other, u=user.id))
    for party_id in (UNKNOWN, theirs):
      assert await create_agreement(ctx, {**RENT, "counterparty_party_id": party_id}, dry_run=False) == missing("counterparty_party_id")
    own = str(await scalar(session, sql, c=ctx.company_id, u=user.id))
    assert (await create_agreement(ctx, {**RENT, "counterparty_party_id": own}, dry_run=True)).ok

  async def test_refuses_a_document_that_is_not_the_companys(self, ctx: OperationContext) -> None:
    assert await create_agreement(ctx, {**RENT, "document_id": UNKNOWN}, dry_run=True) == missing("document_id")
    own = str(await scalar(ctx.session, _DOCUMENT, c=ctx.company_id, u=ctx.user_id))
    assert (await create_agreement(ctx, {**RENT, "document_id": own}, dry_run=True)).ok


class TestUpdateAndEndAgreement:
  @pytest.mark.parametrize("agreement_id", [UNKNOWN, "nope"])
  async def test_answers_not_found_for_an_id_the_company_does_not_have(self, ctx: OperationContext, agreement_id: str) -> None:
    assert await update_agreement(ctx, agreement_id, {"amount": 1}, dry_run=False) == refused("AGREEMENT_NOT_FOUND")
    assert await end_agreement(ctx, agreement_id, {}, dry_run=False) == refused("AGREEMENT_NOT_FOUND")

  async def test_leaves_an_agreement_the_archive_read_from_a_document_to_the_archive(self, ctx: OperationContext) -> None:
    agreement_id = await stored(ctx, origin="derived")
    ((document_id,),) = await rows(ctx, "source_document_id", "agreements")
    derived = refused("AGREEMENT_DERIVED", details={"source_document_id": str(document_id)})
    await refuse_writes(ctx.session, "agreements")
    assert await update_agreement(ctx, agreement_id, {"amount": 1}, dry_run=False) == derived
    assert await end_agreement(ctx, agreement_id, {}, dry_run=False) == derived

  async def test_refuses_an_amount_without_a_period_or_an_end_before_the_start_once_merged_with_the_stored_row(self, ctx: OperationContext) -> None:
    agreement_id = await stored(ctx)
    no_period = await update_agreement(ctx, agreement_id, {"period": None}, dry_run=False)
    assert no_period == refused("VALIDATION_ERROR", "Ange hur ofta beloppet ska betalas.", {"field": "period"})
    ended = await update_agreement(ctx, agreement_id, {"ends_on": "2025-12-31"}, dry_run=False)
    assert ended == refused("VALIDATION_ERROR", "Slutdatumet ligger före startdatumet.", {"field": "ends_on"})

  async def test_writes_only_the_changed_columns_rounded_to_the_ore(self, ctx: OperationContext, synced: Synced) -> None:
    agreement_id = await stored(ctx)
    preview = await update_agreement(ctx, agreement_id, {"amount": Decimal("13000.005")}, dry_run=True, today=TODAY)
    assert preview.preview["changes"] == {"amount": Decimal("13000.01")}
    assert synced.obligations == []
    outcome = await update_agreement(ctx, agreement_id, {"amount": Decimal("13000.005")}, dry_run=False, today=TODAY)
    assert outcome.ok
    assert await rows(ctx, "title, amount, period", "agreements") == [("Hyresavtal kontor", Decimal("13000.01"), "monthly")]
    assert {p.amount for p in synced.obligations[0][1]} == {Decimal("13000.01")}

  async def test_an_update_of_nothing_writes_nothing(self, ctx: OperationContext, synced: Synced) -> None:
    agreement_id = await stored(ctx)
    await refuse_writes(ctx.session, "agreements")
    assert (await update_agreement(ctx, agreement_id, {}, dry_run=False)).data["agreement_id"] == agreement_id
    assert synced.obligations == []

  @pytest.mark.parametrize(("ends_on", "kept"), [("2026-09-30", "2026-09-30"), ("2028-12-31", "2026-10-31"), (None, "2026-10-31")])
  async def test_ends_on_the_day_given_keeping_an_earlier_end_date_and_drops_the_dates(
    self, ctx: OperationContext, synced: Synced, ends_on: str | None, kept: str
  ) -> None:
    agreement_id = await stored(ctx, ends_on=ends_on)
    preview = await end_agreement(ctx, agreement_id, {"ended_on": "2026-10-31"}, dry_run=True, today=TODAY)
    assert preview.preview == {"action": "end", "agreement_id": agreement_id, "title": "Hyresavtal kontor", "ends_on": kept}
    outcome = await end_agreement(ctx, agreement_id, {"ended_on": "2026-10-31"}, dry_run=False, today=TODAY)
    assert (outcome.data["status"], outcome.data["ends_on"]) == ("ended", kept)
    assert [dates for _, dates, _, _ in synced.deadlines] == [[]]

  async def test_does_not_end_before_the_start(self, ctx: OperationContext) -> None:
    outcome = await end_agreement(ctx, await stored(ctx), {"ended_on": "2025-12-31"}, dry_run=False)
    assert outcome == refused("VALIDATION_ERROR", "Avtalet kan inte avslutas före startdatumet.", {"field": "ended_on"})

  async def test_the_daily_job_refreshes_the_active_manual_agreements_and_answers_every_manual_one(self, ctx: OperationContext, synced: Synced) -> None:
    active, ended = await stored(ctx), await stored(ctx, status="ended")
    await stored(ctx, origin="derived")
    ids, refreshed = await refresh_manual_agreements(ctx.session, ctx.company_id, TODAY)
    assert (set(ids), refreshed) == ({active, ended}, 1)
    assert [agreement_id for agreement_id, _ in synced.obligations] == [active]


class TestReadingAgreements:
  async def test_lists_them_with_the_next_payment_and_the_open_dates(self, ctx: OperationContext) -> None:
    rent, derived = await stored(ctx), await stored(ctx, title="Avtal B", origin="derived")
    for due_on, status in (("2026-08-29", "missed"), ("2026-10-01", "missed"), ("2026-11-01", "waived"), ("2026-12-01", "expected")):
      await obligation(ctx, rent, due_on, status)
    await deadline(ctx, f"agreement:{rent}:end")
    await deadline(ctx, f"agreement:{rent}:notice", done=True)
    listed = (await list_agreements(ctx, {}, TODAY)).data["agreements"]
    assert [a["agreement_id"] for a in listed] == [derived, rent]
    assert listed[0]["next_payment"] is None
    assert listed[1]["next_payment"] == {"due_on": "2026-12-01", "amount": 12500, "currency": "SEK", "status": "expected", "direction": "out"}
    assert (listed[1]["notice_deadline"], listed[1]["end_deadline"]) == (None, {"due_date": "2028-12-31", "title": "Löper ut"})
    assert [a["agreement_id"] for a in (await list_agreements(ctx, {"origin": "manual"}, TODAY)).data["agreements"]] == [rent]
    assert (await list_agreements(ctx, {"status": "ended"}, TODAY)).data == {"agreements": []}

  async def test_lists_the_expected_payments_oldest_first_from_60_days_back(self, ctx: OperationContext) -> None:
    rent, loan = await stored(ctx), await stored(ctx, title="Lån")
    for agreement_id, due_on, status in (
      (rent, "2026-12-01", "expected"),
      (rent, "2026-08-29", "expected"),
      (loan, "2026-08-30", "missed"),
      (loan, "2027-01-01", "expected"),
    ):
      await obligation(ctx, agreement_id, due_on, status)

    async def listed(**filter_: str) -> list[tuple[str, str]]:
      outcome = await list_obligations(ctx, filter_, TODAY)
      return [(o["agreement_title"], o["due_on"]) for o in outcome.data["obligations"]]

    assert await listed() == [("Lån", "2026-08-30"), ("Hyresavtal kontor", "2026-12-01"), ("Lån", "2027-01-01")]
    assert await listed(**{"from": "2026-08-29", "to": "2026-08-30"}) == [("Hyresavtal kontor", "2026-08-29"), ("Lån", "2026-08-30")]
    assert await listed(agreement_id=loan, status="missed") == [("Lån", "2026-08-30")]
    assert await list_obligations(ctx, {"agreement_id": UNKNOWN}, TODAY) == refused("AGREEMENT_NOT_FOUND")


class TestSecurities:
  BORGEN = {"kind": "borgen", "description": "Borgen för dotterbolaget", "amount": 300000, "in_favour_of_name": "Banken", "for_group_company": True}
  FI = {"kind": "foretagsinteckning", "description": "FI", "amount": 500000}

  async def test_lists_the_rows_with_the_note_texts_on_the_balance_date(self, ctx: OperationContext) -> None:
    created = await create_security(ctx, {**self.BORGEN, "valid_from": "2025-01-01"}, dry_run=False)
    data = (await list_securities(ctx, balance_date="2026-12-31")).data
    (security,) = data["securities"]
    assert security == created.data
    assert (security["pledged"], security["amount"], data["balance_date"]) == (False, 300000, "2026-12-31")
    expected = "Borgensförbindelser 300\u00a0000 kr. Varav till förmån för koncernföretag 300\u00a0000 kr."
    assert data["note_texts"] == {"securities_pledged": None, "contingent_liabilities": expected}
    assert (await list_securities(ctx, balance_date="2024-12-31")).data["note_texts"]["contingent_liabilities"] is None

  async def test_refuses_a_loan_agreement_that_is_not_the_companys(self, ctx: OperationContext) -> None:
    assert await create_security(ctx, {**self.FI, "agreement_id": UNKNOWN}, dry_run=False) == missing("agreement_id")
    assert (await create_security(ctx, {**self.FI, "agreement_id": await stored(ctx)}, dry_run=False)).ok

  async def test_writes_the_row_with_who_registered_it(self, ctx: OperationContext) -> None:
    preview = await create_security(ctx, self.FI, dry_run=True)
    assert preview.preview == {"action": "create", "security": {**self.FI, "pledged": True}}
    assert await rows(ctx, "id", "securities_and_contingencies") == []
    outcome = await create_security(ctx, self.FI, dry_run=False)
    assert outcome.created
    assert outcome.data["pledged"] is True
    ((id_, user_id, amount),) = await rows(ctx, "id, user_id, amount", "securities_and_contingencies")
    assert (outcome.data["security_id"], user_id, amount) == (str(id_), ctx.user_id, 500000)

  async def test_changes_a_security_and_releases_it_never_before_it_was_given(self, ctx: OperationContext) -> None:
    security_id = (await create_security(ctx, {**self.FI, "valid_from": "2026-01-01"}, dry_run=False)).data["security_id"]
    for unknown in (UNKNOWN, "nope"):
      assert await update_security(ctx, unknown, {"amount": 1}, dry_run=False) == refused("SECURITY_NOT_FOUND")
    early = await update_security(ctx, security_id, {"valid_to": "2025-12-31"}, dry_run=False)
    assert early == refused("VALIDATION_ERROR", "Slutdatumet ligger före startdatumet.", {"field": "valid_to"})
    preview = await update_security(ctx, security_id, {"valid_to": "2026-06-30"}, dry_run=True)
    assert preview.preview == {"action": "update", "security_id": security_id, "changes": {"valid_to": "2026-06-30"}}
    released = await update_security(ctx, security_id, {"valid_to": "2026-06-30"}, dry_run=False)
    assert (released.data["valid_from"], released.data["valid_to"], released.data["amount"]) == ("2026-01-01", "2026-06-30", 500000)
    await refuse_writes(ctx.session, "securities_and_contingencies")
    assert (await update_security(ctx, security_id, {}, dry_run=False)).data == released.data


class TestGroupLinks:
  PARENT = {
    "relation": "parent",
    "counterparty_name": "Ägarbolaget AB",
    "counterparty_org_number": "559000-0000",
    "counterparty_registered_office": "Stockholm",
    "ownership_percent": 100,
  }

  async def test_are_only_for_a_legal_form_that_prepares_an_arsredovisning(self, ctx: OperationContext, session: AsyncSession, user: User) -> None:
    firm = await make_company(session, user, entity_type="enskild_firma")
    theirs = OperationContext(session=session, company_id=firm, user_id=user.id, log=ctx.log)
    assert await create_group_link(theirs, self.PARENT, dry_run=False) == refused("GROUP_LINKS_NOT_FOR_LEGAL_FORM")
    assert await update_group_link(theirs, UNKNOWN, {}, dry_run=False) == refused("GROUP_LINKS_NOT_FOR_LEGAL_FORM")
    assert (await list_group_links(theirs)).data == {"group_links": [], "applies": False}

  async def test_link_another_company_only_when_it_is_in_the_same_team_and_the_callers(self, ctx: OperationContext, session: AsyncSession, user: User) -> None:
    team, other_team = await new_team(session, user), await new_team(session, user)
    own = await make_company(session, user, team_id=team)
    ctx = OperationContext(session=session, company_id=own, user_id=user.id, log=ctx.log)
    refusal = refused("GROUP_LINK_COMPANY_NOT_IN_TEAM")

    async def linked(company_id: UUID) -> OperationOutcome:
      link = {"relation": "subsidiary", "counterparty_name": "Dotter AB", "linked_company_id": str(company_id)}
      return await create_group_link(ctx, link, dry_run=True)

    for company_id in (own, await make_company(session, user, team_id=other_team), await make_company(session, user)):
      assert await linked(company_id) == refusal
    sister = await make_company(session, user, team_id=team)
    assert (await linked(sister)).ok
    not_the_callers = await insert_company(session, await insert_user(session), team_id=team)
    async with as_user(session, user.id):
      assert await linked(not_the_callers) == refusal
      assert (await linked(sister)).ok

  async def test_writes_a_parent_link_for_an_aktiebolag(self, ctx: OperationContext) -> None:
    preview = await create_group_link(ctx, self.PARENT, dry_run=True)
    assert preview.preview == {"action": "create", "group_link": self.PARENT}
    outcome = await create_group_link(ctx, self.PARENT, dry_run=False)
    assert outcome.created
    assert outcome.data["ownership_percent"] == 100
    ((id_, user_id, relation),) = await rows(ctx, "id, user_id, relation", "company_group_links")
    assert (outcome.data["group_link_id"], user_id, relation) == (str(id_), ctx.user_id, "parent")
    assert (await list_group_links(ctx)).data == {"group_links": [outcome.data], "applies": True}

  async def test_refuses_a_party_that_is_not_the_companys(self, ctx: OperationContext) -> None:
    assert await create_group_link(ctx, {**self.PARENT, "party_id": UNKNOWN}, dry_run=False) == missing("party_id")

  async def test_changes_a_link_and_ends_it_never_before_it_began(self, ctx: OperationContext) -> None:
    link_id = (await create_group_link(ctx, {**self.PARENT, "valid_from": "2026-01-01"}, dry_run=False)).data["group_link_id"]
    assert await update_group_link(ctx, "nope", {}, dry_run=False) == refused("GROUP_LINK_NOT_FOUND")
    early = await update_group_link(ctx, link_id, {"valid_to": "2025-12-31"}, dry_run=False)
    assert early == refused("VALIDATION_ERROR", "Slutdatumet ligger före startdatumet.", {"field": "valid_to"})
    preview = await update_group_link(ctx, link_id, {"notes": ""}, dry_run=True)
    assert preview.preview == {"action": "update", "group_link_id": link_id, "changes": {"notes": None}}
    ended = await update_group_link(ctx, link_id, {"valid_to": "2026-06-30"}, dry_run=False)
    assert (ended.data["valid_to"], ended.data["counterparty_name"]) == ("2026-06-30", "Ägarbolaget AB")
    await refuse_writes(ctx.session, "company_group_links")
    assert (await update_group_link(ctx, link_id, {}, dry_run=False)).data == ended.data


class TestRegisterNoteTexts:
  """No TS case of its own (disclosures.ts)."""

  async def test_what_the_registers_say_on_the_balance_date(self, ctx: OperationContext) -> None:
    assert await load_register_note_texts(ctx.session, ctx.company_id, "2026-12-31") is None
    await create_security(ctx, TestSecurities.FI, dry_run=False)
    await create_group_link(ctx, {**TestGroupLinks.PARENT, "valid_from": "2026-06-30"}, dry_run=False)
    assert await load_register_note_texts(ctx.session, ctx.company_id, "2026-12-31") == {
      "securities_pledged": "Företagsinteckningar 500\u00a0000 kr.",
      "contingent_liabilities": None,
      "parent_company": {"name": "Ägarbolaget AB", "org_number": "559000-0000", "city": "Stockholm"},
    }
    texts = await load_register_note_texts(ctx.session, ctx.company_id, "2025-12-31")
    assert texts is not None
    assert texts["parent_company"] is None

  async def test_a_read_that_failed_leaves_the_narrative_alone_and_the_request_going(self, ctx: OperationContext) -> None:
    await ctx.session.execute(text("ALTER TABLE company_group_links RENAME TO company_group_links_gone"))
    assert await load_register_note_texts(ctx.session, ctx.company_id, "2026-12-31") is None
    assert await scalar(ctx.session, "SELECT 1") == 1
