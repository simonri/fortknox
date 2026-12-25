"""Port of bulk-book-route.test.ts (4 cases, src/extensions/general/invoice-inbox/__tests__): POST /items/bulk-book,
Inkorgen's "Bokför valda". The door hands the filed-momsperiod question to the batch core
(api.transactions.categorize_core.bulk_book_matched_inbox_items), with the person's answer kept out of the booking. The
core's holding and recording are banking's tests, the question itself filed_vat_categorize's; here only the wiring, so
the three are replaced as the TS mocked them.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import voucher_warnings_guard
from api.models.user import User
from api.tests.purchasing.inbox_harness import body_of, make_ctx, make_request, route
from api.transactions import categorize_core, filed_vat_categorize
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

pytestmark = pytest.mark.asyncio

ITEM = "11111111-1111-4111-8111-111111111111"
WARNING = {"code": "VAT_PERIOD_ALREADY_FILED", "message_sv": "sv", "message_en": "en", "details": {}}
BODY = {"item_ids": [ITEM], "category": "expense_software"}


class Door:
  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.result: dict[str, Any] = {"booked": [], "skipped": []}
    self.core: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    self.asked: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    self.recorded: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def core(*args: Any, **kwargs: Any) -> Any:
      self.core.append((args, kwargs))
      return self.result

    async def ask(*args: Any, **kwargs: Any) -> Any:
      self.asked.append((args, kwargs))
      return WARNING

    async def record(*args: Any, **kwargs: Any) -> None:
      self.recorded.append((args, kwargs))

    monkeypatch.setattr(categorize_core, "bulk_book_matched_inbox_items", core)
    monkeypatch.setattr(filed_vat_categorize, "filed_period_categorize_warning", ask)
    monkeypatch.setattr(voucher_warnings_guard, "record_voucher_warnings_acknowledged", record)

  async def post(self, body: dict[str, Any]) -> Response:
    ctx, _, _ = make_ctx(self.session, self.company, self.user.id)
    return await route("POST", "/items/bulk-book")(make_request("POST", "/items/bulk-book", body), ctx)

  def handed(self) -> categorize_core.BulkBookInboxFiledVatQuestion:
    """The question the door handed the core on its latest call."""
    return self.core[-1][1]["filed_vat"]


@pytest.fixture
def door(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Door:
  return Door(session, company, user, monkeypatch)


class TestTheFiledMomsperiodQuestion:
  async def test_hands_the_core_the_question_unconfirmed_and_answers_what_the_core_held_back(self, door: Door) -> None:
    held = {"item_id": ITEM, "reason": "filed_vat_period", "detail": "sv", "warning": WARNING}
    door.result = {"booked": [], "skipped": [held]}
    response = await door.post(BODY)
    assert response.status_code == 200
    assert body_of(response) == {"data": {"booked_count": 0, "skipped_count": 1, "booked": [], "skipped": [held]}}
    (session, user_id, company_id, booking), _ = door.core[0]
    assert (session, str(user_id), str(company_id)) == (door.session, str(door.user.id), str(door.company))
    assert ([str(i) for i in booking["item_ids"]], booking["category"]) == ([ITEM], "expense_software")
    assert door.handed().confirmed is False

  async def test_hands_the_answer_on_as_confirmed_and_keeps_the_field_out_of_the_booking(self, door: Door) -> None:
    await door.post({**BODY, "confirm_filed_vat_period": True})
    assert door.handed().confirmed is True
    assert "confirm_filed_vat_period" not in door.core[0][0][3]

  async def test_asks_the_categorize_question_with_the_booking_options_the_core_hands_it_speaking_of_a_booking(self, door: Door) -> None:
    await door.post(BODY)
    booking = {"is_business": True, "category": "expense_software"}
    options = {"on_booked": "refuse", "invoice_match_intercept": False, "without_review": True}
    assert await door.handed().ask("tx-1", booking, options) is WARNING
    args, kwargs = door.asked[0]
    assert (args[0], str(args[1]), str(args[2])) == (door.session, str(door.user.id), str(door.company))
    assert args[3:] == ("tx-1", booking)
    assert kwargs.pop("log") is not None
    assert kwargs == {**options, "subject": "booking"}

  async def test_records_a_booking_made_past_the_warning_on_its_verifikat_as_this_door(self, door: Door) -> None:
    await door.post({**BODY, "confirm_filed_vat_period": True})
    entry_id = str(uuid4())
    await door.handed().record(entry_id, WARNING)
    (session,), kwargs = door.recorded[0]
    assert session is door.session
    assert (str(kwargs["company_id"]), str(kwargs["user_id"]), kwargs["journal_entry_id"]) == (str(door.company), str(door.user.id), entry_id)
    assert (kwargs["warnings"], kwargs["door"]) == ([WARNING], "dashboard_inbox_bulk_book")
