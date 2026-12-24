"""The payment status sync over real orders and signings and a registered fake bank, for the suites of order_sync."""

from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.payment_order_world import minutes_ago
from api.tests.banking.payment_provider_fake import Provider
from api.tests.banking.payment_signing_world import PRODUCT, RCVD, SigningWorld, bank_error, signing_world
from api.transactions.payments import initiation_provider, order_sync
from api.transactions.payments.order_sync import sync_payment_order_statuses
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ACSP = {"providerStatus": "ACSP", "status": "accepted", "messages": []}
ATTEMPT = "auth-1"


def down(status: int = 503) -> Exception:
  """A read the bank did not answer."""
  return bank_error("SERVICE_UNAVAILABLE", status, message="down", retryable=True)


def refused_read() -> Exception:
  return bank_error("FORMAT_ERROR", 422, message="Open Payments GET 400 FORMAT_ERROR")


class Budget:
  """A run budget that answers `answers` in order, the last one repeated, and keeps what it was asked."""

  def __init__(self, *answers: bool) -> None:
    self.answers, self.asked = list(answers), []

  def allows(self, ms: float = 0) -> bool:
    self.asked.append(ms)
    return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


class SyncWorld(SigningWorld):
  def bank(self, **answers: Any) -> Provider:
    provider = Provider(**answers)
    initiation_provider.reset_payment_initiation_providers()
    initiation_provider.register_payment_initiation_provider(provider)
    return provider

  def sessions(self) -> Any:
    @asynccontextmanager
    async def one() -> AsyncIterator[AsyncSession]:
      yield self.session

    return one()

  async def sync(self, *budgets: Any) -> dict[str, Any]:
    return await sync_payment_order_statuses(self.sessions, self.log, *budgets)

  async def at_bank(self, name: str, bic: str = "ESSESESS", sparbank: str | None = None, **columns: Any) -> UUID:
    """A payment `name` (pay-<name>) the bank holds, unsigned unless `columns` say otherwise."""
    held = {"status": "submitted", "provider": "open_payments", "provider_payment_id": f"pay-{name}", "provider_payment_product": PRODUCT}
    order = await self.order(**{**held, **columns})
    await self.pays_from(order, {"bic": bic, "affiliated_aspsp_id": sparbank})
    return order

  async def held(self, *orders: dict[str, Any], started: datetime | None = None, **batch: Any) -> tuple[UUID, list[UUID]]:
    """A signing nobody was seen to finish, whose payments still wait for their BankID."""
    waiting = {"status": "awaiting_signature", "signing_started_at": started or minutes_ago(60 * 24 * 60), "signing_method": "same_device"}
    basket = {"provider_batch_id": "basket-at-bank"} if len(orders) > 1 else {}
    asked = [{"status": "awaiting_signature", **order} for order in orders or ({},)]
    return await self.signing(*asked, **{**waiting, **basket, "provider_authorisation_id": ATTEMPT, **batch})

  async def held_at(self, name: str, bic: str, started_minutes: int) -> UUID:
    """A signing of one payment `name` at the bank `bic`."""
    batch, [order] = await self.held({"provider_payment_id": f"pay-{name}"}, started=minutes_ago(started_minutes))
    await self.pays_from(order, {"bic": bic})
    return batch

  def errors(self, message: str) -> list[dict[str, Any]]:
    return [line for line in self.logged(message) if line["level"] == "error"]

  @asynccontextmanager
  async def refusing(self, table: str, condition: str) -> AsyncIterator[None]:
    """The database refuses every update of `table` that `condition` (on NEW) names."""
    fn = f"refuse_{uuid4().hex[:12]}"
    await self.session.execute(
      text(f"""
        CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS
        $$ BEGIN IF {condition} THEN RAISE EXCEPTION 'connection reset' USING ERRCODE = '08006'; END IF; RETURN NEW; END $$
      """)
    )
    await self.session.execute(text(f"CREATE TRIGGER {fn} BEFORE UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION {fn}()"))
    try:
      yield
    finally:
      await self.session.execute(text(f"DROP TRIGGER {fn} ON {table}"))
      await self.session.execute(text(f"DROP FUNCTION {fn}()"))

  def after_reset(self, meanwhile: Callable[[UUID], Any]) -> None:
    """What another writer does to a signing between its reset and its orders'."""
    real = order_sync._move_attempt

    async def move(session: Any, batch: Any, changes: str, **values: Any) -> int:
      moved = await real(session, batch, changes, **values)
      if changes == "status = 'created'":
        await meanwhile(batch["id"])
      return moved

    self.monkeypatch.setattr(order_sync, "_move_attempt", move)


def reads(provider: Provider) -> list[str]:
  """The payments asked about, in order."""
  return [str(args[1]).removeprefix("pay-") for args in provider.asked("get_payment_state")]


def failing_for(names: tuple[str, ...], error: Callable[[], Exception] = down) -> Callable[..., Any]:
  """A bank that fails the read of the named payments and answers RCVD about every other."""

  async def answer(_party: Any, payment_id: str, _product: str) -> dict[str, Any]:
    if payment_id.removeprefix("pay-") in names:
      raise error()
    return RCVD

  return answer


async def sync_world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> SyncWorld:
  base = await signing_world(session, company, user, monkeypatch)
  return SyncWorld(session, company, user, base.account, monkeypatch)


def no_banks() -> Iterator[None]:
  """Around a test: no provider registered before or after it."""
  initiation_provider.reset_payment_initiation_providers()
  yield
  initiation_provider.reset_payment_initiation_providers()
