"""Port of tests/pg/inbox-approval-verifikat.pg.test.ts: the card beside a row's Godkänn in Rutin shows the verifikat the
approval posts. A supplier invoice from the inbox stages none: its approval registers the invoice and builds the
registration verifikat at the click, so the card asks GET /pending-operations/{id}/verifikat, which runs the approval's own
conversion as a dry run. Each invoice is staged by the agent's tool, previewed through that route, then approved as a
person approves it in Rutin: the rows the preview showed are the rows posted, and the preview wrote nothing.

Every case waits for mcp's tool registry (execute_gnubok_tool), agent's commitPendingOperation and agent's route
(agent.api.15 over agent.api.24's approval-verifikat.ts). The TS passed commitPendingOperation keepFixableRefusals, which
the stub's signature does not take yet.
"""

import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.agent.service import commit_pending_operation
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.currency import riksbanken
from api.mcp.service import execute_gnubok_tool
from api.models.user import User
from api.tests.banking.pg_world import rows
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_fiscal_period, insert_user, scalar, set_active_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.mcp.service.execute_gnubok_tool")]

type Row = tuple[str, Decimal, Decimal]


@dataclass(frozen=True, slots=True)
class InvoiceLine:
  description: str
  line_total: Decimal
  vat_rate: int
  account: str


KONSULTSTOD = InvoiceLine("Konsultstöd", Decimal(1000), 25, "6540")
LEASE = InvoiceLine("Leasing personbil", Decimal(4800), 25, "5615")
HALF_THE_MOMS = {"line_overrides": [{"line_number": 1, "vat_deduction_share": 0.5}]}


@dataclass(frozen=True, slots=True)
class Verifikat:
  entry_date: str
  rows: list[Row]


@dataclass(frozen=True, slots=True)
class Case:
  supplier: str
  currency: str
  lines: tuple[InvoiceLine, ...]
  # Accounts the verifikat must carry, so the case is the case it says it is.
  carries: set[str]
  args: dict[str, Any] = field(default_factory=dict)
  without: set[str] = field(default_factory=set)


CASES = {
  "a Swedish supplier, 25 % moms": Case("swedish_business", "SEK", (KONSULTSTOD,), {"6540", "2641", "2440"}),
  "omvand skattskyldighet: an EU supplier's services": Case(
    "eu_business", "SEK", (InvoiceLine("Hosting", Decimal(10000), 0, "6540"),), {"6540", "2645", "2614", "2440"}, without={"2641"}
  ),
  "an invoice in euro: every row in kronor at the invoice's rate": Case(
    "swedish_business",
    "EUR",
    (InvoiceLine("Mässplats", Decimal("1234.56"), 25, "5910"),),
    {"5910", "2641", "2440"},
    {"exchange_rate_override": 11.4321},
  ),
  "omvand skattskyldighet on an invoice in euro: the fiktiv moms at the rate": Case(
    "eu_business",
    "EUR",
    (InvoiceLine("Licenser", Decimal("987.65"), 0, "5420"),),
    {"5420", "2645", "2614", "2440"},
    {"exchange_rate_override": 11.2468},
  ),
  "begransat momsavdrag: half the moms of a personbil lease": Case(
    "swedish_business", "SEK", (LEASE, InvoiceLine("Försäkring", Decimal(300), 0, "5615")), {"5615", "2641", "2440"}, HALF_THE_MOMS
  ),
}


class World:
  """The signed-in user's company, and the doors the proposal goes through."""

  def __init__(self, session: AsyncSession, client: httpx.AsyncClient, user_id: UUID, company_id: UUID, fiscal_period_id: UUID) -> None:
    self.session, self.client = session, client
    self.user_id, self.company_id, self.fiscal_period_id = user_id, company_id, fiscal_period_id

  async def execute(self, sql: str, **params: Any) -> None:
    statement = text(sql)
    known = {"u": self.user_id, "c": self.company_id, "fp": self.fiscal_period_id, **params}
    await self.session.execute(statement, {name: known[name] for name in statement.compile().params})

  async def supplier(self, supplier_type: str = "swedish_business") -> UUID:
    supplier_id = uuid4()
    name, org_number, vat_number, country = (
      ("Cloudhost GmbH", None, "DE123456789", "DE") if supplier_type == "eu_business" else ("Kontorsleverantören AB", "559900-1234", None, "SE")
    )
    await self.execute(
      """
      INSERT INTO suppliers (id, user_id, company_id, name, org_number, vat_number, country, supplier_type, default_currency)
      VALUES (:id, :u, :c, :name, :org, :vat, :country, :type, 'SEK')
      """,
      id=supplier_id,
      name=name,
      org=org_number,
      vat=vat_number,
      country=country,
      type=supplier_type,
    )
    return supplier_id

  async def inbox_item(self, supplier_id: UUID, number: str, lines: tuple[InvoiceLine, ...] = (KONSULTSTOD,), currency: str = "SEK") -> UUID:
    """An inbox item read as a supplier invoice, its document, and the supplier it was matched to."""
    document_id, item_id = uuid4(), uuid4()
    await self.execute(
      """
      INSERT INTO document_attachments (id, company_id, user_id, storage_path, file_name, sha256_hash, mime_type)
      VALUES (:id, :c, :u, :path, 'faktura.pdf', :sha, 'application/pdf')
      """,
      id=document_id,
      path=f"{self.company_id}/{document_id}.pdf",
      sha=f"sha-{document_id}",
    )
    subtotal = sum((line.line_total for line in lines), Decimal(0))
    vat = sum((line.line_total * line.vat_rate / 100 for line in lines), Decimal(0))
    reading = {
      "documentKind": "supplier_invoice",
      "supplier": {"name": "Leverantören"},
      "invoice": {"invoiceNumber": number, "invoiceDate": "2026-03-02", "dueDate": "2026-04-01", "currency": currency},
      "totals": {"subtotal": subtotal, "vatAmount": vat, "total": subtotal + vat},
      "lineItems": [
        {
          "description": line.description,
          "quantity": 1,
          "unitPrice": line.line_total,
          "lineTotal": line.line_total,
          "vatRate": line.vat_rate,
          "accountSuggestion": line.account,
        }
        for line in lines
      ],
    }
    await self.execute(
      """
      INSERT INTO invoice_inbox_items (id, company_id, user_id, document_id, status, source, extracted_data, matched_supplier_id)
      VALUES (:id, :c, :u, :d, 'received', 'email', CAST(:reading AS jsonb), :supplier)
      """,
      id=item_id,
      d=document_id,
      reading=json.dumps(reading, default=float),
      supplier=supplier_id,
    )
    return item_id

  async def stage(self, item: UUID, args: dict[str, Any] | None = None) -> str:
    """Staged by the agent's tool, as an agent stages it."""
    staged = await execute_gnubok_tool(
      self.session,
      "gnubok_create_supplier_invoice_from_inbox",
      {"inbox_item_id": str(item), "__keyScopes": [], **(args or {})},
      str(self.company_id),
      str(self.user_id),
      {"type": "api_key"},
    )
    assert staged.get("operation_id"), staged
    return str(staged["operation_id"])

  async def preview(self, operation_id: str) -> tuple[int, dict[str, Any] | None]:
    """What the card asks for when it opens."""
    response = await self.client.get(f"/pending-operations/{operation_id}/verifikat")
    return response.status_code, response.json().get("data")

  async def previewed(self, operation_id: str) -> Verifikat:
    status, answer = await self.preview(operation_id)
    assert status == 200
    assert answer is not None and answer["posts"] == "verifikat", answer
    [entry] = answer["verifikat"]
    return Verifikat(
      entry["entry_date"],
      [(line["account_number"], Decimal(str(line["debit_amount"])), Decimal(str(line["credit_amount"]))) for line in entry["lines"]],
    )

  async def approve(self, operation_id: str) -> dict[str, Any]:
    """The approval a person gives with the row's Godkänn."""
    [operation] = await rows(self.session, "SELECT * FROM pending_operations WHERE id = CAST(CAST(:id AS text) AS uuid)", id=operation_id)
    return await run_with_actor(
      CommitActor(type="user"),
      lambda: commit_pending_operation(self.session, self.user_id, self.company_id, operation, commit_method="user_accept", actor={"type": "user"}),
    )

  async def posted(self) -> Verifikat | None:
    """The registration verifikat the approval posted: its date and its rows in order."""
    entries = await rows(
      self.session,
      """
      SELECT je.id, je.entry_date::text AS entry_date
        FROM supplier_invoices si JOIN journal_entries je ON je.id = si.registration_journal_entry_id WHERE si.company_id = :c
      """,
      c=self.company_id,
    )
    if not entries:
      return None
    [entry] = entries
    lines = await rows(
      self.session,
      "SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY sort_order",
      id=entry["id"],
    )
    return Verifikat(entry["entry_date"], [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines])

  async def written(self, operation_id: str, item: UUID) -> dict[str, Any]:
    """Everything an approval writes, to show that a preview writes none of it."""

    async def number(source: str) -> int:
      return int(await scalar(self.session, f"SELECT count(*) FROM {source}", c=self.company_id))

    return {
      "supplier_invoices": await number("supplier_invoices WHERE company_id = :c"),
      "supplier_invoice_items": await number("supplier_invoice_items i JOIN supplier_invoices si ON si.id = i.supplier_invoice_id WHERE si.company_id = :c"),
      "journal_entries": await number("journal_entries WHERE company_id = :c"),
      # Shared by every company: the cache a rate lookup at Riksbanken fills.
      "exchange_rates": await scalar(self.session, "SELECT count(*) FROM exchange_rates"),
      "linked_documents": await number("document_attachments WHERE company_id = :c AND journal_entry_id IS NOT NULL"),
      "suppliers": await rows(self.session, "SELECT * FROM suppliers WHERE company_id = :c ORDER BY id", c=self.company_id),
      "operation": await rows(self.session, "SELECT status, updated_at FROM pending_operations WHERE id = CAST(CAST(:id AS text) AS uuid)", id=operation_id),
      "inbox": await rows(self.session, "SELECT created_supplier_invoice_id, status FROM invoice_inbox_items WHERE id = :id", id=item),
    }


async def new_world(session: AsyncSession, client: httpx.AsyncClient, user_id: UUID, accounting_method: str = "accrual") -> World:
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id)
  await set_active_company(session, user_id, company_id)
  world = World(session, client, user_id, company_id, await insert_fiscal_period(session, user_id, company_id))
  await world.execute(
    """
    INSERT INTO company_settings (user_id, company_id, entity_type, accounting_method, vat_registered, company_name, org_number)
    VALUES (:u, :c, 'aktiebolag', :method, true, 'Konsultbolaget AB', '556677-8899')
    """,
    method=accounting_method,
  )
  return world


class TestThePreviewIsTheVerifikatItsApprovalPosts:
  @pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
  async def test_the_rows_previewed_are_the_rows_posted_and_the_preview_writes_nothing(
    self, session: AsyncSession, client: httpx.AsyncClient, user: User, case: Case
  ) -> None:
    w = await new_world(session, client, user.id)
    item = await w.inbox_item(await w.supplier(case.supplier), f"F-{uuid4().hex[:8]}", case.lines, case.currency)
    operation_id = await w.stage(item, case.args)

    before = await w.written(operation_id, item)
    shown = await w.previewed(operation_id)
    assert await w.written(operation_id, item) == before

    result = await w.approve(operation_id)
    assert result["status"] == "committed", result
    assert await w.posted() == shown
    # The registration is every verifikat the approval posts.
    assert (await w.written(operation_id, item))["journal_entries"] == 1
    accounts = {account for account, _debit, _credit in shown.rows}
    assert accounts >= case.carries
    assert accounts.isdisjoint(case.without)

  async def test_half_the_moms_of_the_lease_is_deducted_and_its_other_half_is_cost_on_the_lease(
    self, session: AsyncSession, client: httpx.AsyncClient, user: User
  ) -> None:
    w = await new_world(session, client, user.id)
    item = await w.inbox_item(await w.supplier(), "F-LEASE", (LEASE,))
    assert (await w.previewed(await w.stage(item, HALF_THE_MOMS))).rows == [("5615", 5400, 0), ("2641", 600, 0), ("2440", 0, 6000)]


class TestThePreviewFollowsTheCompanyAsItIsAtTheClick:
  async def test_vat_registration_switched_off_after_the_staging_the_sellers_moms_is_cost_in_the_preview_and_in_the_approval(
    self, session: AsyncSession, client: httpx.AsyncClient, user: User
  ) -> None:
    w = await new_world(session, client, user.id)
    operation_id = await w.stage(await w.inbox_item(await w.supplier(), "F-REG"))
    await w.execute("UPDATE company_settings SET vat_registered = false WHERE company_id = :c")

    shown = await w.previewed(operation_id)
    assert shown.rows == [("6540", 1250, 0), ("2440", 0, 1250)]
    assert (await w.approve(operation_id))["status"] == "committed"
    assert await w.posted() == shown

  async def test_an_invoice_in_euro_staged_without_a_rate_the_preview_asks_riksbanken_nothing_and_writes_nothing(
    self, session: AsyncSession, client: httpx.AsyncClient, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    asked: list[str] = []

    async def unreachable(url: str) -> Any:
      asked.append(url)
      raise httpx.ConnectError("Riksbanken unreachable")

    monkeypatch.setattr(riksbanken, "_riksbanken_fetch", unreachable)
    w = await new_world(session, client, user.id)
    item = await w.inbox_item(await w.supplier(), "F-NORATE", (InvoiceLine("Mässplats", Decimal(1000), 25, "5910"),), "EUR")
    # Riksbanken does not answer at the staging, so the tool stages the invoice without a rate.
    operation_id = await w.stage(item)
    [operation] = await rows(session, "SELECT params FROM pending_operations WHERE id = CAST(CAST(:id AS text) AS uuid)", id=operation_id)
    assert operation["params"]["exchange_rate"] is None
    asked.clear()

    before = await w.written(operation_id, item)
    assert await w.preview(operation_id) == (200, {"posts": "at_approval"})
    assert asked == []
    assert await w.written(operation_id, item) == before

  async def test_kontantmetoden_the_approval_posts_no_verifikat_now_and_the_preview_says_so(
    self, session: AsyncSession, client: httpx.AsyncClient, user: User
  ) -> None:
    w = await new_world(session, client, user.id, accounting_method="cash")
    operation_id = await w.stage(await w.inbox_item(await w.supplier(), "F-CASH"))

    assert await w.preview(operation_id) == (200, {"posts": "nothing"})
    assert (await w.approve(operation_id))["status"] == "committed"
    assert await w.posted() is None

  async def test_a_fiscal_year_closed_after_the_staging_the_preview_gives_the_approvals_own_refusal_and_nothing_is_posted(
    self, session: AsyncSession, client: httpx.AsyncClient, user: User
  ) -> None:
    w = await new_world(session, client, user.id)
    operation_id = await w.stage(await w.inbox_item(await w.supplier(), "F-CLOSED"))
    await w.execute("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :fp")

    _status, answer = await w.preview(operation_id)
    assert answer is not None
    assert (answer["posts"], answer["code"]) == ("refused", "SI_CREATE_NO_FISCAL_PERIOD")
    assert "räkenskapsår" in answer["message_sv"]
    assert "fiscal year" in answer["message_en"]

    assert (await w.approve(operation_id))["code"] == "SI_CREATE_NO_FISCAL_PERIOD"
    assert await w.posted() is None


class TestTheRoute:
  async def test_another_companys_proposal_is_not_found_and_its_preview_is_not_worked_out(
    self, session: AsyncSession, client: httpx.AsyncClient, user: User
  ) -> None:
    other = await new_world(session, client, await insert_user(session))
    operation_id = await other.stage(await other.inbox_item(await other.supplier(), "F-OTHER"))
    own = await new_world(session, client, user.id)

    assert await own.preview(operation_id) == (404, None)
