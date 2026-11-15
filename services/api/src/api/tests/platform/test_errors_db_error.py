"""Port of src/lib/errors/__tests__/db-error.test.ts: the database-error wrapper, and the classification it exists to
unlock. The headline case is the last group: the OLD bare-error shape still resolves to UNKNOWN_ERROR and the
wrapped one to TRANSIENT_ERROR, so it fails if the wrapper ever stops preserving the code."""

import pytest
from api.common.db_error import db_error, error_cause_tag
from api.common.errors import get_structured_error

# What the driver hands back when Postgres cancels on statement_timeout.
TIMEOUT_ERROR = {"message": "canceling statement due to statement timeout", "code": "57014", "details": None, "hint": None}


class TestDbError:
  def test_preserves_the_sqlstate_which_is_the_whole_point(self) -> None:
    assert db_error(TIMEOUT_ERROR).code == "57014"

  def test_preserves_details_and_hint_for_the_server_log(self) -> None:
    wrapped = db_error(
      {
        "message": "duplicate key value violates unique constraint",
        "code": "23505",
        "details": "Key (company_id, account_number) already exists.",
        "hint": "Use upsert.",
      }
    )
    assert "already exists" in wrapped.details
    assert wrapped.hint == "Use upsert."

  def test_never_renders_the_literal_undefined(self) -> None:
    # A driver-level failure (aborted request, gateway timeout) can arrive with no message at all.
    for shape in ({}, {"message": None}, {"message": ""}, {"message": "   "}, None):
      assert "undefined" not in str(db_error(shape))
      assert "None" not in str(db_error(shape))

  def test_prefixes_with_the_historical_context_by_default(self) -> None:
    assert str(db_error({"message": "boom"})) == "Database error: boom"

  def test_keeps_the_driver_message_verbatim_when_context_is_none(self) -> None:
    assert str(db_error({"message": "boom"}, None)) == "boom"

  def test_accepts_a_custom_context(self) -> None:
    assert str(db_error({"message": "boom"}, 'Database error resolving voucher "A-7"')) == 'Database error resolving voucher "A-7": boom'


class TestErrorCauseTag:
  def test_returns_the_sqlstate_which_carries_no_tenant_data(self) -> None:
    assert error_cause_tag(db_error(TIMEOUT_ERROR)) == "57014"

  def test_falls_back_to_the_error_name_when_there_is_no_code(self) -> None:
    assert error_cause_tag(TypeError("nope")) == "TypeError"

  def test_returns_none_rather_than_inventing_a_tag(self) -> None:
    assert error_cause_tag(Exception("plain")) is None
    assert error_cause_tag(None) is None


class TestClassification:
  def test_classifies_a_wrapped_statement_timeout_as_retryable(self) -> None:
    assert get_structured_error(db_error(TIMEOUT_ERROR)).code == "TRANSIENT_ERROR"

  def test_would_classify_the_old_bare_error_shape_as_unknown_error(self) -> None:
    # The bug, pinned: the driver does not always put "timeout" in its message, so only the code is durable.
    stripped = Exception("some driver text that names no timeout")
    assert get_structured_error(stripped).code == "UNKNOWN_ERROR"
    preserved = db_error({"message": "some driver text that names no timeout", "code": "57014"})
    assert get_structured_error(preserved).code == "TRANSIENT_ERROR"

  def test_does_not_mistake_a_sqlstate_for_one_of_our_own_stable_codes(self) -> None:
    # extract_code only accepts /^[A-Z_]+$/; every SQLSTATE contains digits.
    assert get_structured_error(db_error({"message": "x", "code": "23505"})).code != "23505"


@pytest.mark.asyncio
async def test_wraps_a_real_driver_error_with_its_sqlstate(session) -> None:
  """Fortknox's driver errors (SQLAlchemy over asyncpg) read as supabase-js's {code, message}: the server's own
  message, without SQLAlchemy's prefixes."""
  from sqlalchemy import text
  from sqlalchemy.exc import DBAPIError

  with pytest.raises(DBAPIError) as raised:
    async with session.begin_nested():
      await session.execute(text("SELECT 1/0"))
  wrapped = db_error(raised.value)
  assert wrapped.code == "22012"
  assert str(wrapped) == "Database error: division by zero"
  assert error_cause_tag(raised.value) == "22012"
