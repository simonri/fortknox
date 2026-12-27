"""Ports of src/lib/bokslut/stock-count/__tests__/stock-count.test.ts and stock-count-many-articles.test.ts: the year-end stock
count against Postgres, its freeze triggers, the document archive, the checklist and the real engine. The TS mocked every one of
them; reports' trial balance and corporate's signing requests are still faked."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping import posting_port
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_value
from api.closing import stock_count
from api.closing.stock_count import STOCK_COUNT_MAX_ROWS, StockCountError, register, repository
from api.closing.stock_count.signing import stock_count_pdf_input, sync_stock_count_signing
from api.common.dates import today_iso_stockholm
from api.companies.scoping import company_scope
from api.models.corporate import SigningRequest
from api.signing import requests as signing
from api.tests.bookkeeping.engine_api05 import insert_accounts
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.closing.ledger_balances import fake_trial_balance
from api.tests.fixtures.pg import Line, Seeded, insert_company_member, insert_document, insert_posted_journal_entry, insert_user, scalar, seed_company
from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

KAFFE = {"description": "Kaffe", "quantity": 10, "unit_cost": 100, "write_down_percent": 10, "unit": "st"}
SCAN = {"name": "lista.pdf", "buffer": b"%PDF-1.4\n%%EOF", "type": "application/pdf"}


class Company:
  def __init__(self, session: AsyncSession, seed: Seeded) -> None:
    self.session, self.seed, self.id, self.user = session, seed, seed.company_id, seed.user_id

  def body(self, *rows: Mapping[str, Any], **fields: Any) -> dict[str, Any]:
    return {"fiscal_period_id": str(self.seed.fiscal_period_id), "count_date": "2026-12-31", "rows": list(rows), **fields}

  async def create(self, *rows: Mapping[str, Any], **fields: Any) -> dict[str, Any]:
    return await stock_count.create_stock_count(self.session, self.id, self.user, self.body(*rows or (KAFFE,), **fields))

  async def update(self, count_id: str, *rows: Mapping[str, Any], **fields: Any) -> dict[str, Any]:
    return await stock_count.update_stock_count(self.session, self.id, count_id, self.body(*rows, **fields))

  async def sign(self, count_id: str, signed_on: str = "2027-01-03", file: Mapping[str, Any] | None = None) -> dict[str, Any]:
    input_ = {"signer_name": " Anna Svensson ", "signed_on": signed_on, "file": file}
    return await stock_count.sign_stock_count_manually(self.session, self.id, self.user, count_id, input_)

  async def signed(self, file: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return await self.sign((await self.create())["id"], file=file)

  async def book(self, count_id: str) -> dict[str, Any]:
    return await stock_count.book_stock_count(self.session, self.id, self.user, count_id)

  async def record(self, count_id: str) -> dict[str, Any]:
    return await register.load_stock_count_record(self.session, self.id, count_id)

  async def sync(self, count_id: str) -> dict[str, Any]:
    return await sync_stock_count_signing(self.session, self.id, self.user, await self.record(count_id))

  async def counts(self) -> int:
    return int(await scalar(self.session, "SELECT count(*) FROM inventory_counts WHERE company_id = :c", c=self.id))

  async def entries(self) -> int:
    return int(await scalar(self.session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=self.id))

  async def checklist(self) -> tuple[Any, ...] | None:
    statement = "SELECT state, note, done_by FROM bokslut_checklist_items WHERE company_id = :c AND item_key = 'inventory_valued'"
    row = (await self.session.execute(text(statement), {"c": self.id})).one_or_none()
    return tuple(row) if row else None

  async def hold(self, amount: int) -> None:
    """The ledger holds `amount` on 1460 already."""
    lines = (Line("1460", debit_amount=amount), Line("1930", credit_amount=amount))
    await insert_posted_journal_entry(self.session, self.seed, voucher_number=900, lines=lines)

  async def signing_request(self, status: str, *, expires_at: datetime | None = None) -> tuple[UUID, UUID]:
    """A request of one signer over a document, with the document that carries the signatures."""
    request_id, signed_document = uuid4(), await insert_document(self.session, self.seed, None)
    document = await insert_document(self.session, self.seed, None)
    expires = expires_at or datetime.now(UTC) + timedelta(days=14)
    values = {
      "id": request_id,
      "company_id": self.id,
      "created_by": self.user,
      "created_via": "app",
      "document_id": document,
      "document_sha256": "c" * 64,
      "title": "Inventeringslista",
      "created_at": expires - timedelta(days=14),
      "expires_at": expires,
      "status": status,
      "signed_document_id": signed_document if status == "completed" else None,
    }
    if status != "open":
      values[f"{status}_at"] = datetime(2027, 1, 3, 10, tzinfo=UTC)
    # A signer signs only through the kept trigger's own RPC (corporate); the rows are planted as it leaves them.
    await self.session.execute(text("SET LOCAL session_replication_role = replica"))
    await self.session.execute(insert(SigningRequest).values(values))
    if status == "completed":
      await self.session.execute(
        text("""
          INSERT INTO signing_request_signers
            (company_id, signing_request_id, position, name, token_hash, status, signed_at, bankid_given_name, bankid_surname, user_visible_data)
          VALUES (:c, :r, 1, 'Anna', :hash, 'signed', '2027-01-03T10:00:00Z', 'Anna Maria', 'Svensson', 'text')
        """),
        {"c": self.id, "r": request_id, "hash": "d" * 64},
      )
    await self.session.execute(text("SET LOCAL session_replication_role = origin"))
    return request_id, signed_document

  async def pending(self, status: str, **request: Any) -> tuple[str, UUID, UUID]:
    """A draft out for BankID signing: its id, its request and the signed copy."""
    count_id = (await self.create())["id"]
    request_id, signed_document = await self.signing_request(status, **request)
    await self.session.execute(text("UPDATE inventory_counts SET signing_request_id = :r WHERE id = CAST(:id AS uuid)"), {"r": request_id, "id": count_id})
    return count_id, request_id, signed_document


@pytest_asyncio.fixture
async def company(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Company:
  fake_engine_owner_stubs(monkeypatch)
  fake_trial_balance(monkeypatch)
  seed = await seed_company(session)
  await insert_accounts(session, seed.company_id, seed.user_id, "1460", "1930", "4960")
  return Company(session, seed)


async def refusal(awaitable: Any) -> str:
  with pytest.raises(StockCountError) as refused:
    await awaitable
  return refused.value.code


class TestCreateStockCount:
  async def test_makes_a_draft_on_the_years_balansdag_and_values_every_row_in_ore(self, company: Company) -> None:
    view = await company.create(note=" Lager Malmö ")
    assert {name: view[name] for name in ("company_id", "fiscal_period_id", "balance_date", "count_date", "roll_forward_note", "note", "status")} == {
      "company_id": str(company.id),
      "fiscal_period_id": str(company.seed.fiscal_period_id),
      "balance_date": "2026-12-31",
      "count_date": "2026-12-31",
      "roll_forward_note": None,
      "note": "Lager Malmö",
      "status": "draft",
    }
    [row] = view["rows"]
    assert (row["position"], row["description"], row["category"], row["unit"], row["value"]) == (1, "Kaffe", "goods_for_resale", "st", 900)
    assert view["total_value"] == 900
    assert view["totals"] == [{"category": "goods_for_resale", "cost": 1000, "write_down": 100, "value": 900, "rows": 1}]
    assert await scalar(company.session, "SELECT user_id FROM inventory_counts WHERE company_id = :c", c=company.id) == company.user

  async def test_needs_the_roll_forward_when_the_stock_was_counted_on_another_day(self, company: Company) -> None:
    assert await refusal(company.create(count_date="2027-01-04")) == "STOCK_COUNT_ROLL_FORWARD_REQUIRED"
    assert await refusal(company.create(count_date="2027-01-04", roll_forward_note="  ")) == "STOCK_COUNT_ROLL_FORWARD_REQUIRED"
    assert await company.counts() == 0
    view = await company.create(count_date="2027-01-04", roll_forward_note="Inleveranser avräknade")
    assert (view["count_date"], view["roll_forward_note"]) == ("2027-01-04", "Inleveranser avräknade")
    # Counted on balansdagen there is nothing to roll forward.
    assert (await company.create(roll_forward_note="Inleveranser avräknade"))["roll_forward_note"] is None

  async def test_refuses_a_fiscal_year_that_is_not_the_companys_and_an_unknown_article(self, company: Company) -> None:
    other = await seed_company(company.session)
    assert await refusal(company.create(fiscal_period_id=str(other.fiscal_period_id))) == "STOCK_COUNT_NO_PERIOD"
    assert await refusal(company.create({**KAFFE, "article_id": str(uuid4())})) == "STOCK_COUNT_ARTICLE_NOT_FOUND"
    assert await company.counts() == 0


class TestManyArticles:
  async def articles(self, company: Company, count: int) -> list[str]:
    statement = "INSERT INTO articles (user_id, company_id, name) SELECT :u, :c, 'Artikel ' || n FROM generate_series(1, :n) n RETURNING id"
    return [str(id_) for id_ in await company.session.scalars(text(statement), {"u": company.user, "c": company.id, "n": count})]

  async def test_saves_a_full_count_with_every_row_on_its_own_article(self, company: Company) -> None:
    articles = await self.articles(company, STOCK_COUNT_MAX_ROWS)
    view = await company.create(*({"description": "Artikel", "quantity": 1, "unit_cost": 10, "article_id": id_} for id_ in articles))
    assert [row["article_id"] for row in view["rows"]] == articles
    assert view["total_value"] == 10 * STOCK_COUNT_MAX_ROWS

  async def test_refuses_a_count_of_many_articles_that_names_one_the_company_lacks(self, company: Company) -> None:
    other = await seed_company(company.session)
    [foreign] = await self.articles(Company(company.session, other), 1)
    articles = await self.articles(company, 250)
    articles[200] = foreign
    with pytest.raises(StockCountError) as refused:
      await company.create(*({"description": "Artikel", "quantity": 1, "unit_cost": 10, "article_id": id_} for id_ in articles))
    assert (refused.value.code, refused.value.details) == ("STOCK_COUNT_ARTICLE_NOT_FOUND", {"article_ids": [foreign]})
    assert await company.counts() == 0


class TestUpdateAndDeleteStockCount:
  async def test_refuse_a_signed_count_and_a_count_out_for_bankid_signing(self, company: Company) -> None:
    signed = (await company.signed())["id"]
    assert await refusal(company.update(signed)) == "STOCK_COUNT_LOCKED"
    assert await refusal(stock_count.delete_stock_count(company.session, company.id, signed)) == "STOCK_COUNT_LOCKED"
    pending, *_ = await company.pending("open")
    assert await refusal(company.update(pending)) == "STOCK_COUNT_SIGNING_PENDING"
    assert await refusal(stock_count.delete_stock_count(company.session, company.id, pending)) == "STOCK_COUNT_SIGNING_PENDING"
    assert await company.counts() == 2

  async def test_replaces_a_drafts_rows(self, company: Company) -> None:
    draft = await company.create({**KAFFE, "description": "Te"}, KAFFE, count_date="2027-01-04", roll_forward_note="Framräknat")
    view = await company.update(draft["id"], {**KAFFE, "quantity": 2.5}, note="Lager Malmö")
    assert (view["id"], view["note"], view["count_date"], view["roll_forward_note"]) == (draft["id"], "Lager Malmö", "2026-12-31", None)
    assert [(row["position"], row["description"], row["value"]) for row in view["rows"]] == [(1, "Kaffe", 225)]

  async def test_a_draft_keeps_its_own_balansdag_when_the_year_is_redated(self, company: Company) -> None:
    """Added in the port: the roll-forward is dropped on the count's balance_date, not on the year's new last day."""
    draft = await company.create()
    await company.session.execute(text("UPDATE fiscal_periods SET period_end = '2026-08-31' WHERE id = :p"), {"p": company.seed.fiscal_period_id})
    on_new_end = await company.update(draft["id"], KAFFE, count_date="2026-08-31", roll_forward_note="Framräknat")
    assert (on_new_end["balance_date"], on_new_end["count_date"], on_new_end["roll_forward_note"]) == ("2026-12-31", "2026-08-31", "Framräknat")
    on_balansdag = await company.update(draft["id"], KAFFE, count_date="2026-12-31", roll_forward_note="Framräknat")
    assert (on_balansdag["count_date"], on_balansdag["roll_forward_note"]) == ("2026-12-31", None)

  async def test_keeps_the_fiscal_year_and_the_company(self, company: Company) -> None:
    """Added in the port."""
    draft, other = (await company.create())["id"], await seed_company(company.session)
    assert await refusal(company.update(draft, fiscal_period_id=str(other.fiscal_period_id))) == "STOCK_COUNT_LOCKED"
    assert await refusal(Company(company.session, other).update(draft)) == "STOCK_COUNT_NOT_FOUND"
    assert await refusal(company.update("count-1")) == "STOCK_COUNT_NOT_FOUND"

  async def test_answers_a_count_signed_meanwhile_as_locked_and_changes_nothing(self, company: Company, monkeypatch: pytest.MonkeyPatch) -> None:
    """Added in the port: the freeze trigger's own refusal."""
    draft = await company.record((await company.create())["id"])
    await company.sign(draft["id"])

    async def as_it_was(*_: Any) -> dict[str, Any]:
      return draft

    monkeypatch.setattr(register, "load_stock_count_record", as_it_was)
    assert await refusal(company.update(draft["id"])) == "STOCK_COUNT_LOCKED"
    assert await refusal(stock_count.delete_stock_count(company.session, company.id, draft["id"])) == "STOCK_COUNT_LOCKED"
    assert len(await register.load_stock_count_rows(company.session, company.id, draft["id"])) == 1

  async def test_deletes_a_draft_with_its_rows(self, company: Company) -> None:
    """Added in the port."""
    await stock_count.delete_stock_count(company.session, company.id, (await company.create())["id"])
    assert await company.counts() == 0


class TestListStockCounts:
  async def test_answers_the_companys_counts_newest_first_with_their_totals(self, company: Company) -> None:
    """Added in the port."""
    first = await company.create(KAFFE, {**KAFFE, "unit_cost": 0.335})
    empty = await stock_count.create_stock_count(company.session, company.id, company.user, company.body())
    await company.session.execute(text("UPDATE inventory_counts SET created_at = '2020-01-01' WHERE id = CAST(:id AS uuid)"), {"id": first["id"]})
    listed = await stock_count.list_stock_counts(company.session, company.id, fiscal_period_id=str(company.seed.fiscal_period_id))
    assert [(count["id"], count["row_count"], count["total_value"]) for count in listed] == [(empty["id"], 0, 0), (first["id"], 2, first["total_value"])]
    assert await stock_count.list_stock_counts(company.session, company.id, fiscal_period_id=str(uuid4())) == []


class TestSignStockCountManually:
  async def test_signs_a_draft_with_name_and_day_and_marks_the_checklist_step_done(self, company: Company) -> None:
    view = await company.signed(SCAN)
    assert (view["status"], view["signer_name"], view["total_value"]) == ("signed", "Anna Svensson", 900)
    assert view["signed_at"] == "2027-01-03T11:00:00+00:00"
    document = await company.session.execute(
      text("SELECT id::text, file_name, upload_source, user_id FROM document_attachments WHERE company_id = :c"), {"c": company.id}
    )
    assert [tuple(row) for row in document] == [(view["signed_document_id"], "lista.pdf", "file_upload", company.user)]
    assert await company.checklist() == ("done", "Inventeringslista signerad 2027-01-03 av Anna Svensson", company.user)

  async def test_refuses_an_empty_list(self, company: Company) -> None:
    empty = await stock_count.create_stock_count(company.session, company.id, company.user, company.body())
    assert await refusal(company.sign(empty["id"])) == "STOCK_COUNT_EMPTY"
    assert await company.checklist() is None

  async def test_stamps_a_count_signed_today_with_the_time(self, company: Company) -> None:
    """Added in the port."""
    view = await company.sign((await company.create())["id"], signed_on=today_iso_stockholm())
    assert abs(datetime.now(UTC) - datetime.fromisoformat(view["signed_at"])) < timedelta(minutes=1)

  async def test_refuses_a_scan_that_is_no_document_and_a_count_already_signed(self, company: Company) -> None:
    """Added in the port."""
    draft = (await company.create())["id"]
    with pytest.raises(StockCountError) as refused:
      await company.sign(draft, file={**SCAN, "type": "application/x-msdownload"})
    assert refused.value.code == "STOCK_COUNT_FILE_INVALID"
    assert (refused.value.details or {})["reason"].startswith("Otillåten filtyp")
    await company.sign(draft)
    assert await refusal(company.sign(draft)) == "STOCK_COUNT_LOCKED"


class TestSyncStockCountSigning:
  async def test_signs_the_count_when_its_bankid_request_completed_with_the_bankid_name(self, company: Company) -> None:
    count_id, request_id, signed_document = await company.pending("completed")
    synced = await company.sync(count_id)
    assert {name: synced[name] for name in ("status", "signer_name", "signed_at", "signed_document_id", "signing_request_id")} == {
      "status": "signed",
      "signer_name": "Anna Maria Svensson",
      "signed_at": "2027-01-03T10:00:00+00:00",
      "signed_document_id": str(signed_document),
      "signing_request_id": str(request_id),
    }
    assert await company.checklist() == ("done", "Inventeringslista signerad 2027-01-03 av Anna Maria Svensson", company.user)

  @pytest.mark.parametrize("status", ["cancelled", "declined", "open"])
  async def test_opens_the_draft_again_when_the_request_was_cancelled_declined_or_expired(self, company: Company, status: str) -> None:
    count_id, *_ = await company.pending(status, expires_at=datetime.now(UTC) - timedelta(minutes=1))
    synced = await company.sync(count_id)
    assert (synced["status"], synced["signing_request_id"]) == ("draft", None)
    assert await company.checklist() is None

  async def test_leaves_a_count_without_a_request_alone(self, company: Company, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unread(*_: Any) -> None:
      raise AssertionError("no request to read")

    monkeypatch.setattr(repository, "signing_request", unread)
    record = await company.record((await company.create())["id"])
    assert await sync_stock_count_signing(company.session, company.id, company.user, record) is record

  async def test_leaves_a_count_whose_request_still_runs_as_it_is(self, company: Company) -> None:
    """Added in the port."""
    count_id, request_id, _ = await company.pending("open")
    assert (await company.sync(count_id))["signing_request_id"] == str(request_id)

  async def test_fills_in_the_signed_copy_when_the_seal_was_still_running(self, company: Company) -> None:
    """Added in the port."""
    count_id, request_id, signed_document = await company.pending("completed")
    await company.session.execute(text("SET LOCAL session_replication_role = replica"))
    await company.session.execute(text("UPDATE signing_requests SET signed_document_id = NULL WHERE id = :id"), {"id": request_id})
    assert (await company.sync(count_id))["signed_document_id"] is None
    await company.session.execute(text("UPDATE signing_requests SET signed_document_id = :d WHERE id = :id"), {"d": signed_document, "id": request_id})
    await company.session.execute(text("SET LOCAL session_replication_role = origin"))
    assert (await company.sync(count_id))["signed_document_id"] == str(signed_document)

  async def test_a_viewer_reads_the_count_as_it_was(self, company: Company) -> None:
    """Added in the port."""
    count_id, *_ = await company.pending("completed")
    viewer = await insert_user(company.session)
    await insert_company_member(company.session, company.id, viewer, "viewer")
    async with company_scope(company.session, viewer, company.id):
      view = await stock_count.get_stock_count(company.session, company.id, viewer, count_id)
    assert (view["status"], view["total_value"]) == ("draft", 900)
    assert (await stock_count.get_stock_count(company.session, company.id, company.user, count_id))["status"] == "signed"


class TestRequestStockCountBankIdSignature:
  """Added in the port: the TS has no test of it."""

  @pytest.fixture
  def created(self, company: Company, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    created: list[Any] = []

    async def open_for_signing(*_: Any) -> None:
      return None

    async def create_signing_request(_ctx: OperationContext, input_: Any) -> OperationOutcome:
      created.append(input_)
      request_id, _ = await company.signing_request("open")
      return OperationOutcome(ok=True, data={"signing_request_id": str(request_id)})

    monkeypatch.setattr(signing, "signing_start_refusal", open_for_signing)
    monkeypatch.setattr(signing, "create_signing_request", create_signing_request)
    return created

  async def request(self, company: Company, count_id: str, email: str | None = None) -> OperationOutcome:
    ctx = OperationContext(session=company.session, company_id=company.id, user_id=company.user, log=structlog.get_logger())
    return await stock_count.request_stock_count_bankid_signature(ctx, count_id, {"signer_name": " Anna Svensson ", "email": email})

  async def test_archives_the_list_asks_the_member_to_sign_and_freezes_the_count(self, company: Company, created: list[Any]) -> None:
    count_id = (await company.create())["id"]
    outcome = await self.request(company, count_id, "anna@example.se")
    [input_] = created
    assert (input_["title"], input_["send_email"], input_["created_via"]) == ("Inventeringslista per 2026-12-31", True, "app")
    [signer] = input_["signers"]
    assert (signer["name"], signer["email"], signer["user_id"]) == ("Anna Svensson", "anna@example.se", str(company.user))
    archived = await company.session.execute(
      text("SELECT file_name, mime_type, upload_source FROM document_attachments WHERE id = CAST(:id AS uuid)"), {"id": input_["document_id"]}
    )
    assert tuple(archived.one()) == ("Inventeringslista_2026-12-31.pdf", "application/pdf", "system")
    assert (await company.record(count_id))["signing_request_id"] == outcome.data["signing_request_id"]
    assert await refusal(self.request(company, count_id)) == "STOCK_COUNT_SIGNING_PENDING"

  async def test_leaves_the_draft_open_when_the_company_may_not_sign_or_the_request_was_refused(
    self, company: Company, created: list[Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    count_id = (await company.create())["id"]

    async def refused(*_: Any) -> OperationOutcome:
      return OperationOutcome(ok=False, code="SIGNING_SIGNERS_INVALID")

    async def unavailable(*_: Any) -> str:
      return "SIGNING_UNAVAILABLE"

    monkeypatch.setattr(signing, "create_signing_request", refused)
    assert (await self.request(company, count_id)).code == "SIGNING_SIGNERS_INVALID"
    monkeypatch.setattr(signing, "signing_start_refusal", unavailable)
    assert (await self.request(company, count_id)).code == "SIGNING_UNAVAILABLE"
    assert (await company.record(count_id))["signing_request_id"] is None
    assert created == []


class TestStockCountPdf:
  async def test_says_who_signed_the_list_and_when(self, company: Company) -> None:
    """Added in the port."""
    draft = await company.create()
    input_ = await stock_count_pdf_input(company.session, company.id, draft)
    assert (input_.period_start, input_.period_end, input_.signed_by, input_.signed_on) == ("2026-01-01", "2026-12-31", None, None)
    input_ = await stock_count_pdf_input(company.session, company.id, await company.sign(draft["id"]))
    assert (input_.signed_by, input_.signed_on, input_.total_value) == ("Anna Svensson", "2027-01-03", 900)
    assert (await stock_count.render_stock_count_pdf_for(company.session, company.id, draft)).startswith(b"%PDF")


class TestBookStockCount:
  async def test_previews_the_counted_value_per_kind_against_the_ledger_at_balansdagen(self, company: Company) -> None:
    await company.hold(700)
    signed = await company.signed()
    preview = await stock_count.preview_stock_count_booking(company.session, company.id, signed["id"], record=signed)
    assert (preview["inventory_count_id"], preview["counted_total"], preview["ledger_total"]) == (signed["id"], 900, 700)
    assert preview["adjustments"] == [
      {"category": "goods_for_resale", "stock_account": "1460", "change_account": "4960", "counted": 900, "ledger": 700, "adjustment": 200}
    ]
    assert await stock_count.preview_stock_count_booking(company.session, company.id, signed["id"]) == preview

  async def test_books_one_balanced_year_end_verifikat_through_the_posting_port_and_marks_the_count_booked(
    self, company: Company, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    posted: list[Mapping[str, Any]] = []
    post_journal_entry = posting_port.post_journal_entry

    async def spy(*args: Any, **kwargs: Any) -> Any:
      posted.append(kwargs)
      return await post_journal_entry(*args, **kwargs)

    monkeypatch.setattr(posting_port, "post_journal_entry", spy)
    await company.hold(700)
    signed = await company.signed(SCAN)
    result = await company.book(signed["id"])
    entry = pg_value(result["entry"])
    assert {name: entry[name] for name in ("entry_date", "source_type", "status", "description", "fiscal_period_id")} == {
      "entry_date": "2026-12-31",
      "source_type": "year_end",
      "status": "posted",
      "description": "Lagerförändring enligt inventering per 2026-12-31",
      "fiscal_period_id": str(company.seed.fiscal_period_id),
    }
    assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in entry["lines"]] == [("1460", 200, 0), ("4960", 0, 200)]
    [call] = posted
    # The engine takes the company's year_end series (accounted#58).
    assert "voucher_series" not in call["input_"]
    event = call["event"]()
    assert (event["kind"], event["occurredOn"], event["amount"]) == ("year_end.closing", "2026-12-31", 200)
    assert event["mappingVersion"].startswith("se.inventory-count")
    assert (result["count"]["status"], result["count"]["journal_entry_id"]) == ("booked", entry["id"])
    linked = "SELECT journal_entry_id::text FROM document_attachments WHERE id = CAST(:id AS uuid)"
    assert await scalar(company.session, linked, id=signed["signed_document_id"]) == entry["id"]

  async def test_posts_nothing_when_the_ledger_already_holds_the_count_and_still_marks_it_booked(self, company: Company) -> None:
    await company.hold(900)
    result = await company.book((await company.signed())["id"])
    assert result["entry"] is None
    assert (result["count"]["status"], result["count"]["journal_entry_id"]) == ("booked", None)
    assert await company.entries() == 1

  async def test_refuses_an_unsigned_count_a_booked_count_and_a_year_already_booked(self, company: Company) -> None:
    draft, signed = (await company.create())["id"], (await company.signed())["id"]
    other = (await company.sign((await company.create({**KAFFE, "quantity": 20}))["id"]))["id"]
    assert await refusal(company.book(draft)) == "STOCK_COUNT_NOT_SIGNED"
    await company.book(signed)
    entries = await company.entries()
    assert await refusal(company.book(signed)) == "STOCK_COUNT_ALREADY_BOOKED"
    assert await refusal(company.book(other)) == "STOCK_COUNT_ALREADY_BOOKED"
    assert await company.entries() == entries
