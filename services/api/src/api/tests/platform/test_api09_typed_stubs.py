"""The typed stubs platform.api.09 added for other modules' files (RULINGS 1), pinned to the TS they stand in for.

- api.signing.logo.SigningLogo / MailLogo: src/lib/signing/logo.ts's interfaces (corporate.api.07 ports the file).
- api.signing.brand.SigningSenderBrand: src/lib/signing/brand.ts's interface (corporate.api.07).
- api.cash_accounts.move_twins.LedgerMoveTwins: src/lib/cash-accounts/move-twins.ts, which LEDGER_MOVE_TWINS
  (src/lib/composition/ledger-move-twins.ts, an Object.freeze'd object) implements (banking.api.13).
- api.transactions.deposit_split_booking.DepositSplitBooking: src/lib/transactions/deposit-split-booking.ts, answered
  by DEPOSIT_SPLIT_BOOKING (src/lib/composition/deposit-split-booking.ts, which is depositSplitBooking of
  src/lib/invoices/customer-payment-auto-book.ts, also Object.freeze'd) (banking.api.18, invoicing.api.23).

Each shape keeps the TS members in their order, camelCase made snake_case, with the TS types (number as int for pixel
sizes, `string | null` as `str | None`).
"""

import dataclasses
import typing
from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.cash_accounts.move_twins import LedgerMoveTwins
from api.common.composition.deposit_split_booking import DEPOSIT_SPLIT_BOOKING
from api.common.composition.ledger_move_twins import LEDGER_MOVE_TWINS
from api.common.port_stub import PortStub
from api.invoices import customer_payment_auto_book
from api.signing.brand import SigningSenderBrand
from api.signing.logo import MailLogo, SigningLogo
from api.tests.platform.composition_helpers import api_imports, is_frozen
from api.transactions import channel_twins
from api.transactions.deposit_split_booking import DepositSplitBooking

SESSION: Any = object()


def _fields(shape: type) -> list[tuple[str, Any]]:
  hints = typing.get_type_hints(shape)
  return [(field.name, hints[field.name]) for field in dataclasses.fields(shape)]


def _is_frozen_class(shape: type) -> bool:
  return shape.__dataclass_params__.frozen  # type: ignore[attr-defined]


class TestSigningShapes:
  def test_signing_logo_is_the_ts_interface(self) -> None:
    assert _fields(SigningLogo) == [("data_url", str), ("width", int), ("height", int)]
    assert _is_frozen_class(SigningLogo)

  def test_mail_logo_is_the_ts_interface(self) -> None:
    assert _fields(MailLogo) == [("src", str), ("width", int), ("height", int)]
    assert _is_frozen_class(MailLogo)

  def test_signing_sender_brand_is_the_ts_interface(self) -> None:
    assert _fields(SigningSenderBrand) == [("logo_url", str | None), ("platform_name", str)]
    assert _is_frozen_class(SigningSenderBrand)
    assert SigningSenderBrand(logo_url=None, platform_name="Fortknox").logo_url is None


class TestLedgerMoveTwins:
  def test_the_contract_has_the_ts_members(self) -> None:
    assert [name for name, _ in _fields(LedgerMoveTwins)] == ["module", "prepare", "apply"]
    assert _fields(LedgerMoveTwins)[0] == ("module", str)
    assert _is_frozen_class(LedgerMoveTwins)

  def test_the_answer_is_frozen_owned_by_transactions_and_imports_only_channel_twins(self) -> None:
    assert isinstance(LEDGER_MOVE_TWINS, LedgerMoveTwins)
    assert is_frozen(LEDGER_MOVE_TWINS)
    assert LEDGER_MOVE_TWINS.module == "transactions"
    assert api_imports("api.common.composition.ledger_move_twins") - {"api.cash_accounts.move_twins"} == {"api.transactions.channel_twins"}
    with pytest.raises(dataclasses.FrozenInstanceError):
      LEDGER_MOVE_TWINS.module = "bookkeeping"  # type: ignore[misc]

  @pytest.mark.asyncio
  async def test_prepare_with_the_same_arguments_its_result_untouched(self, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = {"set_aside": [], "over_booked_buckets": 0}
    leaf = AsyncMock(return_value=plan)
    monkeypatch.setattr(channel_twins, "prepare_move_twins", leaf)
    assert await LEDGER_MOVE_TWINS.prepare(SESSION, "company-1", "cash-1", ["cash-2"]) is plan
    leaf.assert_awaited_once_with(SESSION, "company-1", "cash-1", ["cash-2"])

  @pytest.mark.asyncio
  async def test_apply_sets_aside_a_copy_records_the_user_and_answers_the_count(self, monkeypatch: pytest.MonkeyPatch) -> None:
    leaf = AsyncMock(return_value=[{"id": "a"}, {"id": "b"}])
    monkeypatch.setattr(channel_twins, "apply_twins", leaf)
    set_aside = [{"transaction_id": "t1", "twin_transaction_id": "t2"}]
    plan = {"set_aside": set_aside, "over_booked_buckets": 1}
    record = {"actor_user_id": "user-1", "correlation_id": "corr-1"}
    assert await LEDGER_MOVE_TWINS.apply(SESSION, "company-1", plan, record) == 2
    leaf.assert_awaited_once_with(
      SESSION,
      "company-1",
      {"set_aside": set_aside, "over_booked_buckets": 1},
      {"actor": {"type": "user", "id": "user-1"}, "correlation_id": "corr-1", "reason": "ledger_move"},
    )
    assert leaf.await_args is not None
    assert leaf.await_args.args[2]["set_aside"] is not set_aside


class TestDepositSplitBooking:
  def test_the_contract_has_the_ts_members(self) -> None:
    assert [name for name, _ in _fields(DepositSplitBooking)] == ["is_on", "allocations", "book"]
    assert _is_frozen_class(DepositSplitBooking)

  def test_the_answer_is_the_invoices_object_frozen_and_imports_only_it(self) -> None:
    assert DEPOSIT_SPLIT_BOOKING is customer_payment_auto_book.DEPOSIT_SPLIT_BOOKING
    assert isinstance(DEPOSIT_SPLIT_BOOKING, DepositSplitBooking)
    assert is_frozen(DEPOSIT_SPLIT_BOOKING)
    assert api_imports("api.common.composition.deposit_split_booking") - {"api.transactions.deposit_split_booking"} == {
      "api.invoices.customer_payment_auto_book"
    }

  def test_until_invoicing_ports_it_every_member_names_the_ts_source(self) -> None:
    source = "src/lib/invoices/customer-payment-auto-book.ts:depositSplitBooking"
    calls = [
      lambda: DEPOSIT_SPLIT_BOOKING.is_on(SESSION, "company-1"),
      lambda: DEPOSIT_SPLIT_BOOKING.allocations([], [], []),
      lambda: DEPOSIT_SPLIT_BOOKING.book(SESSION, "transaction-1", []),
    ]
    for call in calls:
      with pytest.raises(PortStub) as caught:
        call()
      assert caught.value.source == source
