"""Port of src/lib/supplier-invoices/__tests__/item-account.test.ts (21): moving a supplier-invoice line to another
account keeps its dimensions, and a foreign-currency line moves the kronor its registration booked.

The registration verifikat aggregates the cost per (account, dimensions bag). The move used to add every replacement
line untagged and, on an aggregated verifikat, strike every line on the old account whatever its bag.

plan_account_move and booked_item_dimensions are pure. For move_supplier_invoice_item_account the TS mocked
strikeJournalEntryLines and the BAS backfill and queued the invoice, item and verifikat rows; here those are rows (each
verifikat balanced by a 2440 credit, which no case moves), `strike` replaces journal_entry_corrections.
strike_journal_entry_lines and records its calls, and the item row is read back where the TS asserted the updates.
"""

import json
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.accounts import account_backfill
from api.bookkeeping import journal_entry_corrections
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.supplier_invoice_entries import build_supplier_invoice_registration_entry_input
from api.models.user import User
from api.money import js_math_round, to_double
from api.supplier_invoices.item_account import booked_item_dimensions, move_supplier_invoice_item_account, plan_account_move
from api.tests.bookkeeping.invoice_fakes import make_captured
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.ledger.conftest import insert_period
from api.tests.purchasing.si_fakes import insert_si, momskod, put, rows
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DESC = "Leverantörsfaktura F-1"


def line(id_: str, account_number: str, debit_amount: float, dimensions: dict[str, str] | None = None, line_description: str | None = DESC) -> dict[str, Any]:
  return {
    "id": id_,
    "account_number": account_number,
    "debit_amount": debit_amount,
    "credit_amount": 0,
    "line_description": line_description,
    "dimensions": dimensions or {},
  }


class TestPlanAccountMove:
  async def test_exact_tagged_of_two_equal_amounts_the_line_with_the_items_bag_is_moved(self) -> None:
    plan = plan_account_move(
      [line("l1", "6110", 100, {"6": "P001"}), line("l2", "6110", 100, {"6": "P002"}), line("l3", "2641", 50)], "6110", "6550", 100, "Kablar", {"6": "P002"}
    )
    assert plan == {
      "strike": ["l2"],
      "add": [{"account_number": "6550", "debit_amount": 100, "credit_amount": 0, "line_description": DESC, "dimensions": {"6": "P002"}}],
    }

  async def test_exact_retagged_after_posting_the_replacement_keeps_the_struck_lines_current_bag(self) -> None:
    plan = plan_account_move([line("l1", "6110", 100, {"6": "P009"}), line("l2", "2641", 25)], "6110", "6550", 100, "Kablar", {"6": "P001"})
    assert plan is not None
    assert plan["strike"] == ["l1"]
    [added] = plan["add"]
    assert (added["account_number"], added["debit_amount"], added["dimensions"]) == ("6550", 100, {"6": "P009"})

  async def test_aggregate_with_two_bags_on_the_account_only_the_matching_bags_line_is_split(self) -> None:
    # Items A (P001, 100) and C (P001, 200) were aggregated on one line; item B (P002, 100) has its own. The old
    # planner took B's line for A, since it carries exactly A's amount.
    plan = plan_account_move([line("l1", "6110", 300, {"6": "P001"}), line("l2", "6110", 100, {"6": "P002"})], "6110", "6550", 100, "Kablar", {"6": "P001"})
    assert plan == {
      "strike": ["l1"],
      "add": [
        {"account_number": "6110", "debit_amount": 200, "credit_amount": 0, "line_description": DESC, "dimensions": {"6": "P001"}},
        {"account_number": "6550", "debit_amount": 100, "credit_amount": 0, "line_description": "Kablar", "dimensions": {"6": "P001"}},
      ],
    }

  async def test_an_untagged_item_never_takes_a_tagged_neighbours_cost_into_its_untagged_rest_line(self) -> None:
    plan = plan_account_move([line("l1", "6110", 300), line("l2", "6110", 500, {"6": "P001"})], "6110", "6550", 100, "Kablar")
    assert plan == {
      "strike": ["l1"],
      "add": [
        {"account_number": "6110", "debit_amount": 200, "credit_amount": 0, "line_description": DESC},
        {"account_number": "6550", "debit_amount": 100, "credit_amount": 0, "line_description": "Kablar"},
      ],
    }

  async def test_keys_an_account_dimension_rule_added_at_booking_stay_on_the_moved_line(self) -> None:
    plan = plan_account_move(
      [line("l1", "6110", 100, {"1": "KS01", "6": "P001"}), line("l2", "6110", 100, {"1": "KS01", "6": "P002"})], "6110", "6550", 100, "Kablar", {"6": "P001"}
    )
    assert plan is not None
    assert plan["strike"] == ["l1"]
    assert plan["add"][0]["dimensions"] == {"1": "KS01", "6": "P001"}

  async def test_refuses_rather_than_guesses_when_two_other_bags_could_each_be_the_items(self) -> None:
    plan = plan_account_move([line("l1", "6110", 100, {"6": "P002"}), line("l2", "6110", 100, {"6": "P003"})], "6110", "6550", 100, "Kablar", {"6": "P001"})
    assert plan is None

  async def test_booked_item_dimensions_merges_the_items_bag_over_the_invoice_default(self) -> None:
    assert booked_item_dimensions({"1": "KS01", "6": "P001"}, {"6": "P002"}) == {"1": "KS01", "6": "P002"}
    assert booked_item_dimensions(None, None) == {}


@dataclass
class Strike:
  calls: list[tuple[str, dict[str, Any], bool]] = field(default_factory=list)


@pytest.fixture
def strike(monkeypatch: pytest.MonkeyPatch) -> Strike:
  s = Strike()

  async def strike_lines(_ctx: Any, entry_id: str, input_: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
    s.calls.append((entry_id, input_, dry_run))
    if dry_run:
      return OperationOutcome(ok=True, dry_run=True, preview={"added_lines": input_["lines"]})
    return OperationOutcome(ok=True, data={})

  async def backfill(*_args: Any, **_kwargs: Any) -> list[str]:
    return []

  monkeypatch.setattr(journal_entry_corrections, "strike_journal_entry_lines", strike_lines)
  monkeypatch.setattr(account_backfill, "backfill_standard_bas_accounts", backfill)
  return s


@pytest_asyncio.fixture
async def period(session: AsyncSession, company: UUID, user: User) -> UUID:
  return await insert_period(session, company, user.id, start=date(2026, 1, 1), end=date(2026, 12, 31))


async def verifikat(session: AsyncSession, company: UUID, user: User, period: UUID, lines: list[dict[str, Any]]) -> tuple[str, list[str]]:
  """A posted registration verifikat with these lines (descriptions and bags included), balanced by a 2440 credit."""
  entry_id = uuid4()
  number = (await session.execute(text("SELECT coalesce(max(voucher_number), 0) + 1 FROM journal_entries WHERE company_id = :c"), {"c": company})).scalar_one()
  await session.execute(
    text("""
      INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, entry_date, description, source_type, status, voucher_series, voucher_number)
      VALUES (:id, :u, :c, :p, '2026-09-01', :d, 'supplier_invoice_registered', 'draft', 'A', :n)
    """),
    {"id": entry_id, "u": user.id, "c": company, "p": period, "d": DESC, "n": number},
  )
  net = sum(to_double(entry["debit_amount"]) - to_double(entry["credit_amount"]) for entry in lines)
  balance = {"account_number": "2440", "debit_amount": 0, "credit_amount": js_math_round(net * 100) / 100, "line_description": DESC, "dimensions": {}}
  ids: list[str] = []
  for i, entry in enumerate([*lines, balance]):
    line_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (id, journal_entry_id, account_number, debit_amount, credit_amount, line_description, sort_order, dimensions)
        VALUES (:id, :e, :a, :d, :c, :desc, :s, CAST(:dims AS jsonb))
      """),
      {
        "id": line_id,
        "e": entry_id,
        "a": entry["account_number"],
        "d": entry["debit_amount"],
        "c": entry["credit_amount"],
        "desc": entry.get("line_description"),
        "s": i,
        "dims": json.dumps(entry.get("dimensions") or {}),
      },
    )
    ids.append(str(line_id))
  await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
  return str(entry_id), ids[: len(lines)]


async def invoice_with_item(session: AsyncSession, company: UUID, user: User, item: dict[str, Any], *, entry_id: str | None, **invoice: Any) -> tuple[str, str]:
  invoice_id = await insert_si(session, company, user.id, registration_journal_entry_id=entry_id, **invoice)
  row = await put(session, "supplier_invoice_items", {"supplier_invoice_id": invoice_id, "sort_order": 0, **item})
  return invoice_id, str(row["id"])


async def item_account(session: AsyncSession, item_id: str) -> str:
  return (await rows(session, "SELECT account_number FROM supplier_invoice_items WHERE id = CAST(:id AS uuid)", id=item_id))[0]["account_number"]


def ctx(session: AsyncSession, company: UUID, user: User) -> OperationContext:
  return OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger("test"))


ITEM = {"account_number": "6110", "line_total": 100, "description": "Kablar", "dimensions": {"6": "P001"}}
VERIFIKAT = [
  line("l1", "6110", 300, {"1": "KS01", "6": "P001"}),
  line("l2", "6110", 100, {"1": "KS01", "6": "P002"}),
  line("l3", "2641", 100, {"1": "KS01"}),
]


class TestMoveCarriesTheBagIntoTheRattelse:
  async def test_strikes_only_the_items_line_and_adds_the_split_lines_with_its_bag(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, strike: Strike
  ) -> None:
    entry, ids = await verifikat(session, company, user, period, VERIFIKAT)
    invoice, item = await invoice_with_item(session, company, user, ITEM, entry_id=entry, default_dimensions={"1": "KS01"})

    outcome = await move_supplier_invoice_item_account(ctx(session, company, user), invoice, item, "6550")

    assert (outcome.ok, outcome.data) == (True, {"changed": True, "corrected": True})
    assert strike.calls == [
      (
        entry,
        {
          "strike_line_ids": [ids[0]],
          "lines": [
            {"account_number": "6110", "debit_amount": 200, "credit_amount": 0, "line_description": DESC, "dimensions": {"1": "KS01", "6": "P001"}},
            {"account_number": "6550", "debit_amount": 100, "credit_amount": 0, "line_description": "Kablar", "dimensions": {"1": "KS01", "6": "P001"}},
          ],
        },
        False,
      )
    ]

  async def test_the_dry_run_shows_the_bag_the_moved_cost_keeps_and_hands_the_tagged_lines_to_the_preview(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, strike: Strike
  ) -> None:
    entry, ids = await verifikat(session, company, user, period, VERIFIKAT)
    invoice, item = await invoice_with_item(session, company, user, ITEM, entry_id=entry, default_dimensions={"1": "KS01"})

    outcome = await move_supplier_invoice_item_account(ctx(session, company, user), invoice, item, "6550", dry_run=True)

    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview is not None
    assert outcome.preview["dimensions"] == {"1": "KS01", "6": "P001"}
    assert [added["dimensions"] for added in outcome.preview["rattelse"]["added_lines"]] == [{"1": "KS01", "6": "P001"}, {"1": "KS01", "6": "P001"}]
    [(entry_arg, input_, dry_run)] = strike.calls
    assert (entry_arg, input_["strike_line_ids"], dry_run) == (entry, [ids[0]], True)
    assert await item_account(session, item) == "6110"

  async def test_reverts_the_item_and_answers_no_matching_line_when_the_lines_are_ambiguous(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, strike: Strike
  ) -> None:
    entry, _ = await verifikat(session, company, user, period, [line("l1", "6110", 100, {"6": "P002"}), line("l2", "6110", 100, {"6": "P003"})])
    invoice, item = await invoice_with_item(session, company, user, ITEM, entry_id=entry, default_dimensions={})

    outcome = await move_supplier_invoice_item_account(ctx(session, company, user), invoice, item, "6550")

    assert (outcome.ok, outcome.code) == (False, "SI_ITEM_ACCOUNT_NO_MATCHING_LINE")
    assert strike.calls == []
    assert await item_account(session, item) == "6110"


# A foreign-currency invoice: the registration verifikat books each line in SEK (toSekOrThrow at the invoice's stored
# rate, rounded per line), while supplier_invoice_items.line_total stays in the invoice currency.
RATE = 11.45237


def eur_item(id_: str, account_number: str, line_total: float) -> dict[str, Any]:
  return {
    "id": id_,
    "account_number": account_number,
    "line_total": line_total,
    "description": f"Rad {id_}",
    "dimensions": {},
    "vat_rate": 0.25,
    "vat_amount": js_math_round(line_total * 0.25 * 100) / 100,
    "sort_order": 0,
  }


@pytest.fixture
def registration_lines(monkeypatch: pytest.MonkeyPatch) -> Any:
  """The registration verifikat the real generator books for these items (its fiscal period lookup faked, as the TS
  mocked the fiscal_periods read)."""
  make_captured(monkeypatch)
  fake_supplier_owner_stubs(monkeypatch)

  async def build(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    invoice = {
      "id": "inv-1",
      "currency": "EUR",
      "exchange_rate": RATE,
      "default_dimensions": {},
      "supplier_invoice_number": "F-1",
      "arrival_number": 7,
      "invoice_date": "2026-09-01",
      "reverse_charge": False,
      "vat_treatment": "standard_25",
      "total": sum(i["line_total"] + i["vat_amount"] for i in items),
    }
    built = await build_supplier_invoice_registration_entry_input(None, "company-1", invoice, items, "swedish_business", "Leverantör AB")  # type: ignore[arg-type]
    assert built is not None
    return [
      {
        "account_number": entry["account_number"],
        "debit_amount": to_double(entry["debit_amount"]),
        "credit_amount": to_double(entry["credit_amount"]),
        "line_description": entry.get("line_description"),
        "dimensions": entry.get("dimensions") or {},
      }
      for entry in built["lines"]
      if entry["account_number"] != "2440"
    ]

  return build


def booked_on(lines: list[dict[str, Any]], account: str) -> float:
  return next(entry["debit_amount"] for entry in lines if entry["account_number"] == account)


def item_row(item: dict[str, Any]) -> dict[str, Any]:
  return {k: v for k, v in item.items() if k != "id"}


@pytest.mark.usefixtures("strike")
class TestMoveOnAForeignCurrencyInvoice:
  async def test_exact_strikes_and_re_adds_the_kronor_the_registration_booked_for_the_line(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, strike: Strike, registration_lines: Any
  ) -> None:
    item_a = eur_item("a", "6110", 100.5)
    lines = await registration_lines([item_a, eur_item("b", "6540", 25)])
    entry, ids = await verifikat(session, company, user, period, lines)
    invoice, item = await invoice_with_item(session, company, user, item_row(item_a), entry_id=entry, currency="EUR", exchange_rate=RATE)

    outcome = await move_supplier_invoice_item_account(ctx(session, company, user), invoice, item, "6550")

    assert (outcome.ok, outcome.data) == (True, {"changed": True, "corrected": True})
    booked_6110 = booked_on(lines, "6110")
    assert booked_6110 == 1150.96  # 100.50 EUR at 11.45237, rounded to the öre
    [(_, input_, _)] = strike.calls
    assert input_["strike_line_ids"] == [ids[next(i for i, entry in enumerate(lines) if entry["account_number"] == "6110")]]
    [added] = input_["lines"]
    assert (added["account_number"], added["debit_amount"], added["credit_amount"]) == ("6550", booked_6110, 0)

  async def test_aggregate_the_split_moves_exactly_what_the_registration_books_for_the_line_alone(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, strike: Strike, registration_lines: Any
  ) -> None:
    item_a = eur_item("a", "6110", 100.5)
    item_c = eur_item("c", "6110", 40)
    lines = await registration_lines([item_a, item_c])
    entry, _ = await verifikat(session, company, user, period, lines)
    invoice, item = await invoice_with_item(session, company, user, item_row(item_a), entry_id=entry, currency="EUR", exchange_rate=RATE)

    await move_supplier_invoice_item_account(ctx(session, company, user), invoice, item, "6550")

    # Parity with the generator itself: what it books for A alone moves, what it books for C alone stays.
    alone_a = booked_on(await registration_lines([item_a]), "6110")
    alone_c = booked_on(await registration_lines([item_c]), "6110")
    [(_, input_, _)] = strike.calls
    assert [(added["account_number"], added["debit_amount"]) for added in input_["lines"]] == [("6110", alone_c), ("6550", alone_a)]
    assert js_math_round((alone_a + alone_c) * 100) / 100 == booked_on(lines, "6110")

  async def test_the_dry_run_states_the_invoice_currency_its_amount_is_in(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, registration_lines: Any
  ) -> None:
    # The web's review headline (headlineAmount) reads `amount` with `currency`, so it never shows it as kronor.
    item_a = eur_item("a", "6110", 100.5)
    lines = await registration_lines([item_a])
    entry, _ = await verifikat(session, company, user, period, lines)
    invoice, item = await invoice_with_item(session, company, user, item_row(item_a), entry_id=entry, currency="EUR", exchange_rate=RATE)

    outcome = await move_supplier_invoice_item_account(ctx(session, company, user), invoice, item, "6550", dry_run=True)

    assert outcome.ok and outcome.dry_run and outcome.preview is not None
    assert (float(outcome.preview["amount"]), outcome.preview["currency"]) == (100.5, "EUR")
    assert float(outcome.preview["amount_sek"]) == booked_on(lines, "6110")

  async def test_the_dry_run_of_an_invoice_with_no_verifikat_yet_states_its_currency_too(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, item = await invoice_with_item(session, company, user, item_row(eur_item("a", "6110", 100.5)), entry_id=None, currency="EUR", exchange_rate=RATE)
    outcome = await move_supplier_invoice_item_account(ctx(session, company, user), invoice, item, "6550", dry_run=True)
    assert outcome.ok and outcome.dry_run and outcome.preview is not None
    assert (float(outcome.preview["amount"]), outcome.preview["currency"], outcome.preview["corrects_verifikat"]) == (100.5, "EUR", False)

  async def test_refuses_a_verifikat_booked_invoice_whose_rate_cannot_be_determined_writing_nothing(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, strike: Strike
  ) -> None:
    entry, _ = await verifikat(session, company, user, period, [line("l1", "6110", 1150.96)])
    invoice, item = await invoice_with_item(session, company, user, item_row(eur_item("a", "6110", 100.5)), entry_id=entry, currency="EUR", exchange_rate=None)

    outcome = await move_supplier_invoice_item_account(ctx(session, company, user), invoice, item, "6550")
    preview = await move_supplier_invoice_item_account(ctx(session, company, user), invoice, item, "6550", dry_run=True)

    assert (outcome.ok, outcome.code) == (False, "SI_ITEM_ACCOUNT_FX_RATE_UNKNOWN")
    assert (preview.ok, preview.code) == (False, "SI_ITEM_ACCOUNT_FX_RATE_UNKNOWN")
    assert await item_account(session, item) == "6110"
    assert strike.calls == []

  async def test_an_invoice_with_no_verifikat_yet_still_moves_the_line(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice, item = await invoice_with_item(session, company, user, item_row(eur_item("a", "6110", 100.5)), entry_id=None, currency="EUR", exchange_rate=None)

    outcome = await move_supplier_invoice_item_account(ctx(session, company, user), invoice, item, "6550")

    assert (outcome.ok, outcome.data) == (True, {"changed": True, "corrected": False})
    assert await item_account(session, item) == "6550"

  async def test_a_sek_invoice_moves_line_total_exactly_as_before_whatever_rate_is_on_file(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, strike: Strike
  ) -> None:
    entry, ids = await verifikat(session, company, user, period, [line("l1", "6110", 499.99), line("l2", "2641", 125)])
    invoice, item = await invoice_with_item(session, company, user, item_row(eur_item("a", "6110", 499.99)), entry_id=entry, currency="SEK", exchange_rate=1.5)

    await move_supplier_invoice_item_account(ctx(session, company, user), invoice, item, "6550")

    [(_, input_, _)] = strike.calls
    assert input_ == {
      "strike_line_ids": [ids[0]],
      "lines": [{"account_number": "6550", "debit_amount": 499.99, "credit_amount": 0, "line_description": DESC, "dimensions": {}}],
    }


RC_ITEM = {"account_number": "6540", "line_total": 1000, "description": "Tjänst", "dimensions": {}}


class TestMoveOnAReverseChargeInvoice:
  """A reverse-charge line moved to an account with a box of its own (import ruta 50, trepartshandel ruta 37, the 4598
  offset) would keep the basis pair beside it: declared twice. Refused before the item or the verifikat is touched."""

  @pytest.mark.parametrize(("account", "reason", "box"), [("4545", "other_box", "ruta50"), ("4512", "other_box", "ruta37"), ("4598", "basis_offset", None)])
  async def test_refuses_and_writes_nothing(
    self, session: AsyncSession, company: UUID, user: User, period: UUID, strike: Strike, account: str, reason: str, box: str | None
  ) -> None:
    entry, _ = await verifikat(session, company, user, period, [line("l1", "6540", 1000)])
    invoice, item = await invoice_with_item(session, company, user, RC_ITEM, entry_id=entry, reverse_charge=True)

    outcome = await move_supplier_invoice_item_account(ctx(session, company, user), invoice, item, account)

    assert (outcome.ok, outcome.code) == (False, "SI_REVERSE_CHARGE_ACCOUNT")
    assert outcome.details == {
      "field": "account_number",
      "account_number": account,
      "reason": reason,
      **({"account_box": box} if box else {}),
      "supplier_invoice_item_id": item,
    }
    assert await item_account(session, item) == "6540"
    assert strike.calls == []

  async def test_refuses_a_cost_account_whose_momskod_is_import_in_a_dry_run_too(self, session: AsyncSession, company: UUID, user: User) -> None:
    await momskod(session, company, user.id, "4010", "import_goods", 0.25)
    invoice, item = await invoice_with_item(session, company, user, RC_ITEM, entry_id=None, reverse_charge=True)
    outcome = await move_supplier_invoice_item_account(ctx(session, company, user), invoice, item, "4010", dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "SI_REVERSE_CHARGE_ACCOUNT")
    assert (outcome.details["reason"], outcome.details["account_box"]) == ("other_box", "ruta50")

  @pytest.mark.parametrize(
    ("reverse_charge", "account"),
    [
      pytest.param(True, "6550", id="an ordinary cost account as before"),
      pytest.param(False, "4545", id="without reverse charge 4545 is only an account"),
    ],
  )
  async def test_moves_the_line(self, session: AsyncSession, company: UUID, user: User, strike: Strike, reverse_charge: bool, account: str) -> None:
    invoice, item = await invoice_with_item(session, company, user, RC_ITEM, entry_id=None, reverse_charge=reverse_charge)
    outcome = await move_supplier_invoice_item_account(ctx(session, company, user), invoice, item, account)
    assert (outcome.ok, outcome.data) == (True, {"changed": True, "corrected": False})
    assert await item_account(session, item) == account
