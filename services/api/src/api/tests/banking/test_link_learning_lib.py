"""Port of src/lib/transactions/__tests__/link-learning.test.ts (25 cases): a bank row linked onto one existing verifikat
teaches its bank text (crm#1746): at once when a person or an agent chose the pair, after a repetition when the matcher
did, and never from a clearing, an invoice's verifikat, a samlingsverifikat or a text that names no one.

The TS's mocked rows are database rows and its recorded writes the stored categorization_templates.
"""

from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.bookkeeping.counterparty_db import insert_template, template_rows
from api.tests.ledger.conftest import insert_entry, insert_period
from api.transactions.link_learning import learn_from_bank_link, learn_from_bank_links
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PENSION_TEXT = "ACME PENSION"

type Line = tuple[str, int, int]

# Tjänstepension with särskild löneskatt: the multi-line shape the agent asked for.
PENSION_LINES: list[Line] = [("7412", 10000, 0), ("7533", 2426, 0), ("2514", 0, 2426), ("1930", 0, 10000)]

PENSION_PATTERN = [
  {"account": "7412", "type": "business", "side": "debit", "ratio": 0.6734},
  {"account": "7533", "type": "business", "side": "debit", "ratio": 0.1633},
  {"account": "2514", "type": "business", "side": "credit", "ratio": 0.1633},
]

# A storage rental: part of the invoice at 25 %, part without moms, 125 kr of moms on 725 kr.
MIXED_MOMS: list[Line] = [("5010", 600, 0), ("2641", 125, 0), ("1930", 0, 725)]


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.period = period
    self.before: list[dict[str, Any]] = []

  async def verifikat(self, lines: Sequence[Line], *, source_type: str = "manual", on: date = date(2026, 11, 3)) -> UUID:
    async with replica(self.session):
      entry, _ = await insert_entry(self.session, self.company, self.user.id, self.period, lines, source_type=source_type, entry_date=on)
    return entry

  async def row(
    self,
    entry: UUID | None,
    *,
    name: str = PENSION_TEXT,
    amount: int = -10000,
    on: date = date(2026, 11, 3),
    method: str | None = "manual",
    **columns: Any,
  ) -> UUID:
    async with replica(self.session):
      return await insert_transaction(
        self.session,
        self.company,
        self.user.id,
        amount=amount,
        tx_date=on,
        description=name,
        original_description=name,
        journal_entry_id=entry,
        reconciliation_method=method if entry else None,
        **columns,
      )

  async def linked(self, lines: Sequence[Line], *, source_type: str = "import", on: date = date(2026, 11, 3), **row: Any) -> dict[str, Any]:
    """A bank row and the verifikat it was just linked onto, as the learner is handed the pair."""
    entry = await self.verifikat(lines, source_type=source_type, on=on)
    return {"transactionId": str(await self.row(entry, on=on, **row)), "journalEntryId": str(entry)}

  async def template(self, **columns: Any) -> dict[str, Any]:
    stored = await insert_template(
      self.session,
      self.company,
      **{
        "counterparty_name": "acme pension",
        "counterparty_aliases": [],
        "credit_account": "1930",
        "vat_account": None,
        "vat_treatment": None,
        "line_pattern": None,
        "occurrence_count": 3,
        "source": "user_approved",
        "corrections": 0,
        "is_active": True,
        **columns,
      },
    )
    self.before = await template_rows(self.session, self.company)
    return stored

  async def learn(self, link: Any, teaching: Any) -> Any:
    return await learn_from_bank_link(self.session, self.company, link, teaching)

  async def templates(self) -> list[dict[str, Any]]:
    return await template_rows(self.session, self.company)

  async def assert_unwritten(self) -> None:
    assert await self.templates() == self.before


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user, await insert_period(session, company, user.id))


def holds(row: dict[str, Any], **expected: Any) -> None:
  """toMatchObject. A pattern follows its lines' ids, which are random here, so its entries compare by account."""

  def value(entry: Any) -> Any:
    return sorted(entry, key=lambda e: e["account"]) if isinstance(entry, list) and entry and isinstance(entry[0], dict) else entry

  assert {key: value(row[key]) for key in expected} == {key: value(v) for key, v in expected.items()}


class TestExplicitLinksTeachAtOnce:
  async def test_learns_the_bank_text_with_the_multi_line_pattern_of_the_verifikat_pension_plus_loneskatt(self, world: World) -> None:
    link = await world.linked(PENSION_LINES, source_type="manual")
    assert await world.learn(link, "explicit") == {"outcome": "learned"}
    [stored] = await world.templates()
    holds(
      stored,
      company_id=str(world.company),
      counterparty_name="acme pension",
      counterparty_aliases=["acme pension"],
      debit_account="7412",
      credit_account="1930",
      line_pattern=PENSION_PATTERN,
      occurrence_count=1,
      source="user_approved",
      last_seen_date="2026-11-03",
    )

  async def test_learns_a_simple_cost_with_its_moms_on_the_legacy_fields(self, world: World) -> None:
    link = await world.linked([("6110", 1000, 0), ("2641", 250, 0), ("1930", 0, 1250)], amount=-1250, name="Kontorsbolaget")
    await world.learn(link, "explicit")
    [stored] = await world.templates()
    holds(
      stored,
      counterparty_name="kontorsbolaget",
      debit_account="6110",
      credit_account="1930",
      vat_account="2641",
      vat_treatment="standard_25",
      line_pattern=None,
    )

  async def test_for_a_vat_registered_company_linking_a_verifikat_without_moms_onto_a_25_template_corrects_it(self, world: World) -> None:
    await world.session.execute(
      text("""
        INSERT INTO company_settings (user_id, company_id, vat_registered) VALUES (:u, :c, true)
        ON CONFLICT (company_id) DO UPDATE SET vat_registered = true
      """),
      {"u": world.user.id, "c": world.company},
    )
    await world.template(counterparty_name="kontorsbolaget", debit_account="6110", vat_treatment="standard_25", vat_account="2641", occurrence_count=5)
    link = await world.linked([("6110", 1000, 0), ("1930", 0, 1000)], source_type="manual", amount=-1000, name="Kontorsbolaget")
    await world.learn(link, "explicit")
    [stored] = await world.templates()
    holds(stored, vat_treatment=None, occurrence_count=1, corrections=1)

  async def test_learns_a_card_row_with_the_bank_placeholder_on_its_bank_leg(self, world: World) -> None:
    link = await world.linked([("6970", 500, 0), ("2890", 0, 500)], source_type="manual", amount=-500, name="Bokhandeln")
    await world.learn(link, "explicit")
    [stored] = await world.templates()
    holds(stored, debit_account="6970", credit_account="1930")


class TestAutomaticLinksTeachOnlyOnceTheSameTextRepeats:
  async def two_months(self, world: World, october: Sequence[Line], november: Sequence[Line], **row: Any) -> tuple[Any, Any]:
    return (
      await world.linked(october, on=date(2026, 10, 3), method="auto_exact", **row),
      await world.linked(november, on=date(2026, 11, 3), method="auto_exact", **row),
    )

  async def test_teaches_nothing_from_the_first_link_of_a_bank_text(self, world: World) -> None:
    assert await world.learn(await world.linked(PENSION_LINES), "automatic") == {"outcome": "awaiting_repetition"}
    await world.assert_unwritten()

  async def test_teaches_on_the_second_link_of_the_same_text_onto_the_same_accounts_both_links_counted(self, world: World) -> None:
    _, november = await self.two_months(world, PENSION_LINES, PENSION_LINES)
    assert await world.learn(november, "automatic") == {"outcome": "learned"}
    [stored] = await world.templates()
    holds(stored, counterparty_name="acme pension", line_pattern=PENSION_PATTERN, occurrence_count=2, source="auto_learned")

  async def test_counts_the_rows_of_one_run_for_each_other_in_date_order_the_first_waits_the_second_teaches(self, world: World) -> None:
    october, november = await self.two_months(world, PENSION_LINES, PENSION_LINES)
    results = await learn_from_bank_links(world.session, world.company, [november, october], "automatic")
    assert results == {october["transactionId"]: {"outcome": "awaiting_repetition"}, november["transactionId"]: {"outcome": "learned"}}
    assert len(await world.templates()) == 1

  async def test_does_not_count_an_earlier_link_onto_other_accounts(self, world: World) -> None:
    _, november = await self.two_months(world, [("7410", 10000, 0), ("1930", 0, 10000)], PENSION_LINES)
    assert await world.learn(november, "automatic") == {"outcome": "awaiting_repetition"}
    await world.assert_unwritten()

  async def test_counts_on_a_template_that_already_holds_the_shape_without_touching_its_pattern(self, world: World) -> None:
    before = await world.template(debit_account="7412", line_pattern=PENSION_PATTERN)
    assert await world.learn(await world.linked(PENSION_LINES, method="auto_exact"), "automatic") == {"outcome": "reapproved"}
    [stored] = await world.templates()
    holds(stored, occurrence_count=4, source="user_approved", line_pattern=before["line_pattern"], debit_account="7412", corrections=0)

  async def test_never_changes_a_template_that_books_the_text_on_other_accounts(self, world: World) -> None:
    await world.template(debit_account="7410")
    assert await world.learn(await world.linked(PENSION_LINES, method="auto_exact"), "automatic") == {"outcome": "conflicts_template"}
    await world.assert_unwritten()

  async def test_never_counts_on_a_template_with_the_same_pair_but_fewer_accounts(self, world: World) -> None:
    # Fortknox's own case: the TS suite only has the shape differing together with the pair.
    await world.template(debit_account="7412")
    assert await world.learn(await world.linked(PENSION_LINES, method="auto_exact"), "automatic") == {"outcome": "conflicts_template"}
    await world.assert_unwritten()

  async def test_never_reads_a_template_with_the_same_accounts_but_another_pair_as_a_correction(self, world: World) -> None:
    await world.template(debit_account="7533", line_pattern=PENSION_PATTERN)
    assert await world.learn(await world.linked(PENSION_LINES, method="auto_exact"), "automatic") == {"outcome": "conflicts_template"}
    await world.assert_unwritten()

  async def test_never_changes_a_template_that_books_the_same_accounts_with_other_moms(self, world: World) -> None:
    await world.template(debit_account="5420", vat_account="2645", vat_treatment="reverse_charge")
    link = await world.linked([("5420", 250, 0), ("1930", 0, 250)], amount=-250, method="auto_exact")
    assert await world.learn(link, "automatic") == {"outcome": "conflicts_template"}
    await world.assert_unwritten()


class TestAVerifikatWithMomsOfNoOneRate:
  ROW: dict[str, Any] = {"amount": -725, "name": "FORRADSHYRA AB"}
  HELD: dict[str, Any] = {
    "counterparty_name": "forradshyra",
    "counterparty_aliases": ["forradshyra ab"],
    "debit_account": "5010",
    "occurrence_count": 7,
  }

  async def test_the_matchers_link_never_counts_it_as_one_more_approval_of_a_template_without_moms(self, world: World) -> None:
    await world.template(**self.HELD)
    assert await world.learn(await world.linked(MIXED_MOMS, method="auto_exact", **self.ROW), "automatic") == {"outcome": "conflicts_template"}
    await world.assert_unwritten()

  async def test_a_persons_link_corrects_a_template_without_moms_to_unknown_moms(self, world: World) -> None:
    await world.template(**self.HELD)
    await world.learn(await world.linked(MIXED_MOMS, **self.ROW), "explicit")
    [stored] = await world.templates()
    holds(stored, vat_treatment="unknown", vat_account="2641", occurrence_count=1, corrections=1)

  async def test_the_matcher_counts_it_on_a_template_whose_moms_is_unknown(self, world: World) -> None:
    await world.template(**{**self.HELD, "vat_account": "2641", "vat_treatment": "unknown", "occurrence_count": 2})
    assert await world.learn(await world.linked(MIXED_MOMS, method="auto_exact", **self.ROW), "automatic") == {"outcome": "reapproved"}
    [stored] = await world.templates()
    holds(stored, occurrence_count=3, vat_treatment="unknown", corrections=0)

  async def test_does_not_count_an_earlier_link_with_other_moms_on_the_same_accounts_as_the_repetition(self, world: World) -> None:
    await world.linked([("5010", 580, 0), ("2641", 145, 0), ("1930", 0, 725)], on=date(2026, 10, 3), method="auto_exact", **self.ROW)
    november = await world.linked(MIXED_MOMS, method="auto_exact", **self.ROW)
    assert await world.learn(november, "automatic") == {"outcome": "awaiting_repetition"}
    await world.assert_unwritten()


class TestNeverTaughtWhoeverLinked:
  @pytest.mark.parametrize(
    ("lines", "amount"),
    [
      pytest.param([("2440", 10000, 0), ("1930", 0, 10000)], -10000, id="a payables clearing (2440 against the bank)"),
      pytest.param([("1930", 10000, 0), ("1510", 0, 10000)], 10000, id="a receivables clearing (the bank against 1510)"),
      pytest.param([("2440", 9990, 0), ("6570", 10, 0), ("1930", 0, 10000)], -10000, id="a clearing with a fee beside it"),
    ],
  )
  async def test_a_clearing(self, world: World, lines: list[Line], amount: int) -> None:
    link = await world.linked(lines, source_type="manual", amount=amount)
    assert await world.learn(link, "explicit") == {"outcome": "skipped", "reason": "clearing_account"}
    await world.assert_unwritten()

  async def test_a_samlingsverifikat_a_verifikat_another_row_holds_too(self, world: World) -> None:
    entry = await world.verifikat(PENSION_LINES)
    tx = await world.row(entry, amount=-5000)
    await world.row(entry, amount=-5000)
    result = await world.learn({"transactionId": str(tx), "journalEntryId": str(entry)}, "explicit")
    assert result == {"outcome": "skipped", "reason": "samlingsverifikat"}
    await world.assert_unwritten()

  async def test_a_row_anchored_to_more_than_this_verifikat_a_residual_booking_a_split(self, world: World) -> None:
    link = await world.linked(PENSION_LINES, source_type="manual")
    async with replica(world.session):
      await world.session.execute(
        text("""
          INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
          VALUES (:u, :c, :t, :je, -1, 'other')
        """),
        {"u": world.user.id, "c": world.company, "t": link["transactionId"], "je": uuid4()},
      )
    assert await world.learn(link, "explicit") == {"outcome": "skipped", "reason": "several_verifikat"}

  @pytest.mark.parametrize("name", ["INTERNET BET 4", "Lön"])
  async def test_a_bank_text_that_names_no_counterpart(self, world: World, name: str) -> None:
    link = await world.linked(PENSION_LINES, source_type="manual", name=name)
    assert await world.learn(link, "explicit") == {"outcome": "skipped", "reason": "no_counterparty"}
    await world.assert_unwritten()

  async def test_a_verifikat_a_supplier_invoice_payment_points_at_kontantmetoden_books_the_cost_on_it(self, world: World) -> None:
    link = await world.linked(PENSION_LINES, source_type="manual")
    invoice = await insert_supplier_invoice(world.session, world.company, world.user.id)
    async with replica(world.session):
      await world.session.execute(
        text("""
          INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, journal_entry_id)
          VALUES (:u, :c, :si, '2026-11-03', 10000, 'SEK', :je)
        """),
        {"u": world.user.id, "c": world.company, "si": invoice, "je": link["journalEntryId"]},
      )
    assert await world.learn(link, "explicit") == {"outcome": "skipped", "reason": "invoice_settlement"}

  async def test_a_row_that_settles_a_supplier_invoice(self, world: World) -> None:
    link = await world.linked(PENSION_LINES, source_type="manual", supplier_invoice_id=uuid4())
    assert await world.learn(link, "explicit") == {"outcome": "skipped", "reason": "invoice_settlement"}

  async def test_a_verifikat_a_salary_run_made(self, world: World) -> None:
    link = await world.linked(PENSION_LINES, source_type="salary_payment")
    assert await world.learn(link, "explicit") == {"outcome": "skipped", "reason": "entry_not_learnable"}

  async def test_a_verifikat_whose_bank_leg_is_more_than_the_row(self, world: World) -> None:
    link = await world.linked(PENSION_LINES, source_type="manual", amount=-4000)
    assert await world.learn(link, "explicit") == {"outcome": "skipped", "reason": "bank_leg_mismatch"}


class TestAFailureToLearn:
  async def test_is_answered_never_raised(self, world: World) -> None:
    # The TS's queued read error: a lookup the database refuses. The link's own transaction goes on.
    result = await world.learn({"transactionId": "tx-1", "journalEntryId": "je-1"}, "explicit")
    assert result == {"outcome": "failed"}
    assert (await world.session.execute(text("SELECT 1"))).scalar_one() == 1
