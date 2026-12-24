"""Port of src/lib/payments/orders/__tests__/skattekonto-underway.test.ts: what the bank payments to the skattekonto already cover that the
synced saldo cannot show yet. The TS read the signing as an object or a one-row array, the two shapes PostgREST's embed was typed as; here
it is the row's join, so that case reads real orders. A signing start is a timestamp or None, never a text that is no date."""

from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.tests.banking.payment_signing_world import TAX, signing_world
from api.transactions.payments.order_skattekonto_day import read_skattekonto_payments_towards
from api.transactions.payments.order_skattekonto_underway import is_skattekonto_payment_underway, skattekonto_payments_covering
from api.transactions.payments.order_status import UNANSWERED_SIGNING_MINUTES
from sqlalchemy.ext.asyncio import AsyncSession

FETCHED = datetime(2026, 10, 16, 5, tzinfo=UTC)
NOW = datetime(2026, 10, 16, 10, tzinfo=UTC)
AFTER_FETCH = datetime(2026, 10, 16, 8, tzinfo=UTC)
EIGHT_DAYS = 8 * 24 * 60


def signing(minutes: float, status: str = "awaiting_signature") -> dict[str, Any]:
  """A signing started `minutes` before NOW; by default one nobody finished."""
  return {"status": status, "signing_started_at": NOW - timedelta(minutes=minutes)}


def order(amount: str, status: str, signing: Mapping[str, Any] | None = None, executed_at: datetime | None = None) -> dict[str, Any]:
  return {"amount": Decimal(amount), "status": status, "executed_at": executed_at, "signing": signing}


class TestSkattekontoPaymentsCovering:
  def test_counts_orders_on_their_way_and_executed_ones_the_saldo_cannot_show_yet_never_a_draft(self) -> None:
    orders = [
      order("1000.10", "approved"),
      order("200", "awaiting_signature", signing(5)),
      order("300", "executed", executed_at=AFTER_FETCH),
      # Executed before the fetch: already in the saldo.
      order("400", "executed", executed_at=AFTER_FETCH - timedelta(days=1)),
      order("500", "draft"),
    ]
    assert skattekonto_payments_covering(orders, FETCHED, NOW) == Decimal("1500.10")

  def test_without_a_snapshot_counts_only_the_orders_on_their_way(self) -> None:
    orders = [order("100", "accepted"), order("300", "executed", executed_at=AFTER_FETCH)]
    assert skattekonto_payments_covering(orders, None, NOW) == 100
    assert skattekonto_payments_covering([], FETCHED, NOW) == 0


class TestAPaymentWaitingForItsBankId:
  """crm#1721."""

  def covered(self, signing: Mapping[str, Any] | None) -> Decimal:
    return skattekonto_payments_covering([order("5000", "awaiting_signature", signing)], FETCHED, NOW)

  def test_counts_while_its_signing_can_still_finish(self) -> None:
    assert self.covered(signing(1)) == 5000
    assert self.covered(signing(UNANSWERED_SIGNING_MINUTES - 1)) == 5000

  def test_stops_counting_once_its_signing_started_too_long_ago_so_the_shortfall_shows_again(self) -> None:
    assert self.covered(signing(UNANSWERED_SIGNING_MINUTES)) == 0
    # Eight days on, as the reported payment stood.
    assert self.covered(signing(EIGHT_DAYS)) == 0

  @pytest.mark.asyncio
  async def test_reads_the_signing_of_an_order_as_its_row_holds_it(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    world = await signing_world(session, company, user, monkeypatch)
    waiting = {**TAX, "status": "awaiting_signature", "requested_execution_date": date(2026, 11, 11)}
    batch, _ = await world.signing({**waiting, "amount": Decimal(5000)}, status="awaiting_signature", signing_started_at=NOW - timedelta(minutes=1))

    async def covered() -> Decimal:
      [found] = await read_skattekonto_payments_towards(session, company, "2026-11-12")
      return skattekonto_payments_covering([{**found, "executed_at": None}], FETCHED, NOW)

    assert await covered() == 5000
    await world.change("payment_order_batches", batch, {"signing_started_at": NOW - timedelta(minutes=UNANSWERED_SIGNING_MINUTES)})
    assert await covered() == 0

  def test_counts_nothing_when_no_signing_of_it_is_known_to_have_started(self) -> None:
    assert self.covered(None) == 0
    assert self.covered({"status": "awaiting_signature", "signing_started_at": None}) == 0
    assert self.covered({"status": "created", "signing_started_at": None}) == 0

  def test_lets_a_read_that_saw_the_signing_finish_win_at_any_age_signed_while_the_bank_confirms_it_or_moved_on(self) -> None:
    # The BankID finalised and the bank still answers RCVD.
    assert self.covered(signing(EIGHT_DAYS, "signed")) == 5000
    assert self.covered(signing(EIGHT_DAYS, "awaiting_second_signer")) == 5000
    # A read moved the order on: its old signing no longer matters.
    read = [
      order("5000", "accepted", signing(EIGHT_DAYS)),
      order("700", "awaiting_second_signer", signing(EIGHT_DAYS)),
      order("300", "executed", signing(EIGHT_DAYS), AFTER_FETCH),
    ]
    assert skattekonto_payments_covering(read, FETCHED, NOW) == 6000

  def test_measures_the_window_from_the_signing_start_alone(self) -> None:
    # A failed read writes nothing, so every later run finds this same row and the same answer.
    waiting = order("5000", "awaiting_signature", signing(UNANSWERED_SIGNING_MINUTES - 10))
    runs = [is_skattekonto_payment_underway(waiting, NOW + timedelta(minutes=later)) for later in (0, 5, 9, 10, 15, 60, 24 * 60)]
    assert runs == [True, True, True, False, False, False, False]
