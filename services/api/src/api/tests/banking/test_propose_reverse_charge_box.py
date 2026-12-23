"""Port of src/lib/transactions/__tests__/propose-reverse-charge-box.test.ts (15).

A learned counterpart of one pair that books reverse charge stores no box: it replays the EU-service default (ruta 21, basis
4535). Ruta 21 is a service from a seller in another EU country, ruta 22 one from a seller outside the EU (Skatteverket,
"Fylla i momsdeklarationen", fält 21 and 22), so the default is right only when the seller is in the EU.

Seen: a software seller outside the EU booked on 5420 with the ruta 22 basis pair (4531/4598) every month, while the learned
pair proposed ruta 21 and, settled after three bookings, booked it from the row's one click.

The pair now books from one click only when its box is confirmed: by the cost account (a BAS basis account, or a momskod that
reports ruta 20-24), or by the company's posted bookings of the counterparty, every reverse charge among them in the box the
pair books. Anything else asks.

The check (reverse-charge-box-evidence.ts, called by propose.ts) stands on the reverse-charge helpers of bookkeeping's
vat-entries.ts and proposal.ts at f55bc8614, so the cases it decides are strict behind_pin on propose.ts (banking.delta.19)."""

from collections.abc import Sequence
from dataclasses import dataclass
from importlib import import_module
from itertools import count
from typing import Any

import pytest
from api.agent.suggestion_log.classify import offered_suggestions
from api.bookkeeping.proposal import why_text_sv
from api.bookkeeping.vat_entries import chart_vat_treatments_of
from api.tests.banking.ingest_world import failing_statement
from api.tests.banking.propose_world import ProposeWorld, world
from api.tests.fixtures.accounted_rows import make_categorization_template
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.port_manifest import behind_pin
from api.transactions.category_suggestions import row_proposal
from api.transactions.direct_booking import DIRECT_BOOKING_ON, review_reason
from api.vat import service as vat
from sqlalchemy import text

__all__ = ["world"]

BOX = behind_pin("files", "src/lib/transactions/propose.ts", "markUnconfirmedReverseChargeBoxes")
HISTORY = behind_pin("files", "src/lib/transactions/propose.ts", "historyConfirmsBox (reverse-charge-box-evidence.ts)")
LOG = pytest.mark.needs_stub("api.agent.suggestion_log.classify.offered_suggestions")

# resolveVatTreatmentRuta on a class 4-6 account, for the momskoder these cases configure.
_RUTA = {"reverse_charge_eu_services": "ruta21", "reverse_charge_non_eu_services": "ruta22"}


@pytest.fixture(autouse=True)
def _vat(monkeypatch: pytest.MonkeyPatch) -> None:
  """vat's reading of a momskod, while it is a stub."""
  fake_if_stubbed(monkeypatch, vat, "is_account_vat_treatment", lambda value: value in vat.ACCOUNT_VAT_TREATMENTS)
  fake_if_stubbed(monkeypatch, vat, "resolve_vat_treatment_ruta", lambda treatment, *_: {"box": _RUTA[treatment], "side": "debit"})


type Line = tuple[str, float, float]
type Booking = dict[str, Any]

_seq = count(1)


def booking(*lines: Line, amount: float = -230) -> Booking:
  n = next(_seq)
  return {
    "transaction_id": f"earlier-{n}",
    "date": "2026-09-11",
    "amount": amount,
    "journal_entry_id": f"entry-{n}",
    "settlement_ledger": None,
    "lines": [{"account": account, "debit": debit, "credit": credit} for account, debit, credit in lines],
  }


def reverse_charge(basis: str, cost: str = "5420") -> Booking:
  """A service bought on 5420 with its basis pair in the given box and the fiktiv moms beside it."""
  return booking((cost, 230, 0), (basis, 230, 0), ("4598", 0, 230), ("2645", 57.5, 0), ("2614", 0, 57.5), ("1930", 0, 230))


def outside_eu() -> Booking:
  return reverse_charge("4531")


def inside_eu() -> Booking:
  return reverse_charge("4535")


def on_own_account(account: str) -> Booking:
  """The cost booked on an account that reports its own box: no basis pair."""
  return booking((account, 230, 0), ("2645", 57.5, 0), ("2614", 0, 57.5), ("1930", 0, 230))


def swedish_moms() -> Booking:
  return booking(("5420", 184, 0), ("2641", 46, 0), ("1930", 0, 230))


def pair(**overrides: Any) -> dict[str, Any]:
  return make_categorization_template(
    **{
      "id": "tpl-cloud",
      "counterparty_name": "cloudvendor",
      "counterparty_aliases": ["cloudvendor"],
      "debit_account": "5420",
      "credit_account": "1930",
      "vat_treatment": "reverse_charge",
      "vat_account": "2645",
      "occurrence_count": 8,
      "mode": "propose",
      **overrides,
    }
  )


@dataclass
class Offer:
  lead: dict[str, Any]
  proposals: list[dict[str, Any]]
  reason: str | None


async def propose(world: ProposeWorld, template: dict[str, Any], booked: Any = ()) -> Offer:
  """The row's offer with the counterpart matched; `booked`: its posted bookings, or the error their read fails with."""
  tx = await world.row("Cloudvendor", -230)
  world.match(tx, template, 0.9)
  world.booked = booked if isinstance(booked, Exception) else {"Cloudvendor": list(booked)} if booked else {}
  proposals = await world.of(tx)
  lead = row_proposal(proposals)
  assert lead is not None
  return Offer(lead, proposals, review_reason(lead, DIRECT_BOOKING_ON))


async def momskod(world: ProposeWorld, account: str, treatment: str, rate: float) -> None:
  await world.session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance,
                                     default_vat_treatment, default_vat_rate)
      VALUES (:u, :c, :a, 'Programvaror', CAST(left(:a, 1) AS int), left(:a, 2), 'expense', 'debit', :t, :r)
      ON CONFLICT (company_id, account_number) DO UPDATE
        SET default_vat_treatment = EXCLUDED.default_vat_treatment, default_vat_rate = EXCLUDED.default_vat_rate
    """),
    {"u": world.user.id, "c": world.company, "a": account, "t": treatment, "r": rate},
  )


@pytest.mark.asyncio
class TestALearnedReverseChargePairBooksFromOneClickOnlyWhenItsBoxIsConfirmed:
  @BOX
  async def test_asks_when_the_company_books_the_counterparty_in_ruta_22_and_the_pair_books_ruta_21(self, world: ProposeWorld) -> None:
    offer = await propose(world, pair(), [outside_eu(), outside_eu(), outside_eu()])
    assert offer.lead["source"] == "counterparty"
    assert offer.lead["reverse_charge_box_unconfirmed"] is True
    assert offer.reason == "evidence"

  @BOX
  async def test_says_why_to_an_agent(self, world: ProposeWorld) -> None:
    why = why_text_sv((await propose(world, pair(), [outside_eu()])).lead)
    assert "ruta 21" in why
    assert "ruta 22" in why

  @LOG
  async def test_the_log_records_it(self, world: ProposeWorld) -> None:
    logged = offered_suggestions((await propose(world, pair(), [outside_eu()])).proposals)["suggestions"]
    assert logged[0]["evidence"]["reverse_charge_box_unconfirmed"] is True

  @BOX
  async def test_asks_when_the_books_mix_the_two_boxes(self, world: ProposeWorld) -> None:
    assert (await propose(world, pair(), [inside_eu(), outside_eu(), inside_eu()])).reason == "evidence"

  @BOX
  @pytest.mark.parametrize("booked", [(), (swedish_moms(),)], ids=["no booking", "Swedish moms"])
  async def test_asks_when_no_posted_reverse_charge_of_the_counterparty_is_in_the_books(self, world: ProposeWorld, booked: Sequence[Booking]) -> None:
    offer = await propose(world, pair(), booked)
    assert offer.lead["reverse_charge_box_unconfirmed"] is True
    assert offer.reason == "evidence"

  @BOX
  async def test_asks_when_the_books_cannot_be_read(self, world: ProposeWorld) -> None:
    assert (await propose(world, pair(), RuntimeError("timeout"))).reason == "evidence"

  @BOX
  async def test_asks_when_the_chart_cannot_be_read_even_with_every_posted_reverse_charge_in_ruta_21(self, world: ProposeWorld) -> None:
    # Without the momskoder the history's accounts read by number alone.
    async with failing_statement(world.session, "FROM chart_of_accounts"):
      offer = await propose(world, pair(), [inside_eu(), inside_eu()])
    assert offer.lead["reverse_charge_box_unconfirmed"] is True
    assert offer.reason == "evidence"

  @BOX
  async def test_books_from_one_click_as_before_when_every_posted_reverse_charge_is_in_ruta_21(self, world: ProposeWorld) -> None:
    offer = await propose(world, pair(), [inside_eu(), inside_eu(), swedish_moms()])
    assert "reverse_charge_box_unconfirmed" not in offer.lead
    assert offer.reason is None
    # The old pin booked it without asking the books.
    assert world.asked == [["Cloudvendor"]]

  async def test_books_as_before_without_reading_the_books_when_the_cost_account_is_a_basis_account(self, world: ProposeWorld) -> None:
    offer = await propose(world, pair(debit_account="4535"))
    assert "reverse_charge_box_unconfirmed" not in offer.lead
    assert offer.reason is None
    assert world.asked == []

  async def test_books_as_before_when_the_cost_accounts_momskod_reports_the_box(self, world: ProposeWorld) -> None:
    await momskod(world, "5420", "reverse_charge_non_eu_services", 0.25)
    offer = await propose(world, pair(), [outside_eu()])
    assert "reverse_charge_box_unconfirmed" not in offer.lead
    assert offer.reason is None

  async def test_leaves_a_pair_without_reverse_charge_and_a_learned_pattern_with_its_basis_pair_alone(self, world: ProposeWorld) -> None:
    plain = await propose(world, pair(vat_treatment="standard_25", vat_account="2641"))
    assert "reverse_charge_box_unconfirmed" not in plain.lead
    assert plain.reason is None
    assert world.asked == []

    pattern = await propose(
      world,
      pair(
        vat_treatment=None,
        vat_account=None,
        line_pattern=[
          {"account": "5420", "type": "business", "side": "debit", "ratio": 1},
          {"account": "4531", "type": "business", "side": "debit", "ratio": 1},
          {"account": "4598", "type": "business", "side": "credit", "ratio": 1},
        ],
      ),
    )
    assert "reverse_charge_box_unconfirmed" not in pattern.lead
    assert world.asked == []


def confirms(bookings: Sequence[Booking], kind: str, *momskoder: tuple[str, str, float]) -> bool:
  """history_confirms_box with the chart's momskoder (account, treatment, rate)."""
  evidence: Any = import_module("api.transactions.reverse_charge_box_evidence")
  chart = chart_vat_treatments_of([{"account_number": a, "default_vat_treatment": t, "default_vat_rate": r} for a, t, r in momskoder])
  return bool(evidence.history_confirms_box(bookings, kind, chart))


@HISTORY
class TestHistoryConfirmsBox:
  def test_confirms_only_a_box_every_posted_reverse_charge_of_the_counterparty_booked(self) -> None:
    assert confirms([inside_eu(), inside_eu()], "eu_services") is True
    assert confirms([outside_eu()], "non_eu_services") is True
    assert confirms([inside_eu(), outside_eu()], "eu_services") is False
    assert confirms([outside_eu()], "eu_services") is False

  def test_reads_the_box_off_a_cost_account_that_reports_it_itself_the_charts_momskod_included(self) -> None:
    assert confirms([on_own_account("4531")], "eu_services") is False
    assert confirms([on_own_account("4535")], "eu_services") is True
    outside = ("6540", "reverse_charge_non_eu_services", 0.25)
    assert confirms([on_own_account("6540")], "non_eu_services", outside) is True
    assert confirms([on_own_account("6540")], "non_eu_services") is False
    assert confirms([on_own_account("6540")], "eu_services", outside) is False

  def test_confirms_the_box_only_at_the_sats_the_pair_books_an_eu_service_at_12_is_not_one_at_25(self) -> None:
    assert confirms([reverse_charge("4536")], "eu_services") is False
    assert confirms([on_own_account("6540")], "eu_services", ("6540", "reverse_charge_eu_services", 0.12)) is False

  def test_confirms_nothing_without_a_posted_reverse_charge_or_with_one_whose_box_it_cannot_read(self) -> None:
    assert confirms([], "eu_services") is False
    assert confirms([swedish_moms()], "eu_services") is False
    # Fiktiv moms with no basis anywhere: the box was never declared.
    assert confirms([on_own_account("6540")], "eu_services") is False

  def test_reads_purchases_only_a_refund_says_nothing_about_the_box_of_the_next_purchase(self) -> None:
    refund = booking(("1930", 230, 0), ("4598", 230, 0), ("4531", 0, 230), ("2614", 57.5, 0), ("2645", 0, 57.5), ("5420", 0, 230), amount=230)
    assert confirms([inside_eu(), refund], "eu_services") is True
