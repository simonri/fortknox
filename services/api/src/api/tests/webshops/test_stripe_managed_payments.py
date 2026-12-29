"""Port of the Managed Payments cases of the sync in src/extensions/general/stripe/__tests__/transaction-sync.test.ts."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.accounts.ops import attempt
from api.models.user import User
from api.stripe_payments.repository import StripeRepository
from api.tests.webshops.conftest import insert
from api.tests.webshops.stripe_feed import CREATED, DAY, Feed, amounts, charge, iso, managed_sale, payout
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ACCOUNT_OPTION = {"stripe_account": "acct_1"}
TAX_FREE = {"fee": 770, "fee_details": [{"amount": 770, "currency": "sek", "type": "stripe_fee"}]}


@pytest.fixture
def feed(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Feed:
  return Feed(session, company, user, monkeypatch, "2026-07-23T10:00:00.000Z")


async def later_run(feed: Feed, budget_ms: int | None = None) -> Any:
  return await feed.sync(await feed.connection(iso(CREATED - DAY)), budget_ms)


async def store(feed: Feed, external_id: str, amount: str) -> None:
  await insert(
    feed.session,
    "transactions",
    company_id=feed.company,
    user_id=feed.user.id,
    date=date(2026, 7, 7),
    description=f"stored {external_id}",
    amount=Decimal(amount),
    currency="SEK",
    external_id=f"stripe_acct_1_{external_id}",
    import_source="stripe",
  )


async def test_reads_no_payment_intent_for_an_account_that_does_not_use_managed_payments(feed: Feed) -> None:
  feed.stripe.holds(charge())
  await later_run(feed)
  assert feed.stripe.session_calls == [({"limit": 10}, ACCOUNT_OPTION)]
  assert feed.stripe.intent_calls == []
  assert len(feed.rows) == 2
  assert not any("stripe_managed_payments" in r for r in feed.rows)


async def test_asks_nothing_extra_of_stripe_on_a_run_without_a_sale(feed: Feed) -> None:
  feed.stripe.holds(payout())
  await later_run(feed)
  assert len(feed.rows) == 1
  assert (feed.stripe.session_calls, feed.stripe.intent_calls) == ([], [])


async def test_marks_only_the_sales_whose_payment_intent_has_managed_payments(feed: Feed) -> None:
  feed.stripe.sessions = [True]
  feed.stripe.intent = lambda intent: intent == "pi_mp_1"
  # A sale to a business with no tax withheld is still a Managed Payments sale.
  feed.stripe.holds(managed_sale(**TAX_FREE), charge(id="txn_own_1", created=CREATED + 60))

  await later_run(feed)

  stored = {t["external_id"]: t["stripe_managed_payments"] for t in await feed.transactions()}
  assert {i for i, managed in stored.items() if managed} == {"stripe_acct_1_txn_mp_1", "stripe_acct_1_txn_mp_1_fee"}
  assert not any("stripe_managed_payments" in r for r in feed.rows if "txn_own_1" in r["external_id"])
  # Read on the connected account, as every other call of the feed.
  assert sorted(feed.stripe.intent_calls) == [("pi_1", ACCOUNT_OPTION), ("pi_mp_1", ACCOUNT_OPTION)]


async def test_takes_withheld_tax_as_the_sign_of_managed_payments_without_the_probe(feed: Feed) -> None:
  feed.stripe.intent = lambda _intent: True
  feed.stripe.holds(managed_sale())
  await later_run(feed)
  assert feed.stripe.session_calls == []
  assert [r["stripe_managed_payments"] for r in feed.rows] == [True, True, True]


async def test_goes_on_unmarked_when_the_probe_fails(feed: Feed) -> None:
  feed.stripe.sessions = RuntimeError("rate limited")
  feed.stripe.holds(charge())
  summary = await later_run(feed)
  assert summary.errors == 0
  assert feed.stripe.intent_calls == []
  assert [i for i, _ in amounts(feed.rows)] == ["txn_charge_1", "txn_charge_1_fee"]
  assert feed.log.of("warning", "managed payments probe failed; sales are left unmarked")[0]["error"] == "rate limited"


def raising(error: Exception) -> Any:
  def read(_intent: str) -> bool:
    raise error

  return read


async def test_fails_the_run_when_a_payment_intent_cannot_be_read(feed: Feed) -> None:
  # The sale is marked on the next run instead of never.
  feed.stripe.intent = raising(RuntimeError("api down"))
  feed.stripe.holds(managed_sale())
  with pytest.raises(RuntimeError, match="api down"):
    await later_run(feed)
  assert (feed.ingested, feed.cursor_writes) == ([], [])


async def test_marks_the_connection_revoked_when_a_payment_intent_read_finds_access_gone(feed: Feed) -> None:
  error = RuntimeError("The provided key does not have access to account")
  error.code = "account_invalid"  # type: ignore[attr-defined]
  feed.stripe.intent = raising(error)
  feed.stripe.holds(managed_sale())
  connection = await feed.connection(iso(CREATED - DAY))
  assert (await feed.sync(connection)).revoked is True
  assert (await feed.reload(connection["id"]))["status"] == "revoked"


async def test_keeps_a_sale_imported_before_the_split_whole(feed: Feed) -> None:
  # No tax row beside a stored fee row that holds the tax.
  feed.stripe.intent = lambda _intent: True
  feed.stripe.holds(managed_sale())
  await store(feed, "txn_mp_1_fee", "-29.7")
  await later_run(feed)
  assert [i for i, _ in amounts(feed.rows)] == ["txn_mp_1", "txn_mp_1_fee"]


async def test_adds_the_tax_row_when_the_stored_fee_row_is_already_the_split_one(feed: Feed) -> None:
  feed.stripe.intent = lambda _intent: True
  feed.stripe.holds(managed_sale())
  await store(feed, "txn_mp_1_fee", "-7.7")
  await later_run(feed)
  assert "txn_mp_1_withheld_tax" in [i for i, _ in amounts(feed.rows)]


async def test_reads_no_payment_intent_for_a_sale_whose_rows_are_all_stored(feed: Feed) -> None:
  feed.stripe.sessions = [True]
  feed.stripe.holds(managed_sale(), charge(id="txn_new", created=CREATED + 60, source={"id": "ch_2", "object": "charge", "payment_intent": "pi_new"}))
  for external_id, amount in (("txn_mp_1", "110"), ("txn_mp_1_fee", "-7.7"), ("txn_mp_1_withheld_tax", "-22")):
    await store(feed, external_id, amount)
  await later_run(feed)
  assert [intent for intent, _ in feed.stripe.intent_calls] == ["pi_new"]


async def test_stops_at_the_deadline_before_every_payment_intent_of_a_chunk_is_read(feed: Feed) -> None:
  feed.fast_ingest()
  feed.stripe.sessions = [True]
  # A full first chunk of ordinary sales, then nine Managed Payments sales whose reads take two minutes each: past the deadline after the
  # first, so the rest are never read. That chunk is not ingested, and the cursor stays below it.
  own = [charge(id=f"txn_own_{i:03d}", created=CREATED + i, fee=0) for i in range(200)]
  managed = [
    managed_sale(id=f"txn_mp_{i}", created=CREATED + 300 + i, source={"id": f"ch_mp_{i}", "object": "charge", "payment_intent": f"pi_mp_{i}"})
    for i in range(9)
  ]

  def read(intent: str) -> bool:
    if intent.startswith("pi_mp_"):
      feed.clock.ms += 120_000
    return intent.startswith("pi_mp_")

  feed.stripe.intent = read
  feed.stripe.holds(*own, *managed)

  summary = await later_run(feed, 60_000)

  assert summary.deadline_reached is True
  assert len(feed.ingested) == 1
  assert not any("txn_mp_" in r["external_id"] for r in feed.rows)
  assert feed.cursor_writes[-1] == iso(CREATED + 199)
  # No read starts once the deadline has passed.
  assert len([intent for intent, _ in feed.stripe.intent_calls if intent.startswith("pi_mp_")]) < 9


async def test_bounds_the_probe_and_every_payment_intent_read_under_a_deadline(feed: Feed) -> None:
  feed.stripe.sessions = [True]
  feed.stripe.holds(charge())
  await later_run(feed, 200_000)
  bounded = {**ACCOUNT_OPTION, "max_network_retries": 1}
  assert feed.stripe.session_calls[0][1] == bounded
  assert feed.stripe.intent_calls == [("pi_1", bounded)]


async def test_fails_rather_than_risk_the_tax_twice_when_the_stored_rows_cannot_be_read(feed: Feed, monkeypatch: pytest.MonkeyPatch) -> None:
  feed.stripe.intent = lambda _intent: True
  feed.stripe.holds(managed_sale())

  async def broken(repository: StripeRepository, _ids: list[str]) -> Any:
    return await attempt(repository.session, "SELECT 1/0")

  monkeypatch.setattr(StripeRepository, "stored_amounts", broken)
  with pytest.raises(RuntimeError, match="stored Stripe rows could not be read: division by zero"):
    await later_run(feed)
  assert feed.ingested == []
