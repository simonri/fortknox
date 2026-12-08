"""Port of src/lib/company/__tests__/accounting-method.test.ts (api.companies.accounting_method).

The two SETTINGS_ACCOUNTING_METHOD_* codes joined lib/errors/structured-errors.ts at the f55bc8614 pin, after
api.common.error_registry was generated: the registry cases are behind the pin until platform's delta of that file
regenerates it.
"""

import pytest
from api.common.errors import get_structured_error
from api.common.structured_errors import get_error_entry
from api.companies.accounting_method import (
  ACCOUNTING_METHOD_MISSING,
  ACCOUNTING_METHOD_UNREADABLE,
  AccountingMethodUnavailableError,
  SettingsRead,
  check_accounting_method,
  parse_accounting_method,
  require_accounting_method,
)
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

STRUCTURED_ERRORS_AT_PIN = behind_pin("files", "src/lib/errors/structured-errors.ts", "the code joins the registry with platform's delta")


class TestRequireAccountingMethod:
  def test_returns_the_stored_method_from_a_readable_row(self) -> None:
    assert require_accounting_method(SettingsRead(data={"accounting_method": "cash"})) == "cash"
    assert require_accounting_method(SettingsRead(data={"accounting_method": "accrual"})) == "accrual"

  def test_refuses_a_failed_read_instead_of_defaulting_to_accrual_accounted_58(self) -> None:
    with pytest.raises(AccountingMethodUnavailableError) as raised:
      require_accounting_method(SettingsRead(data=None, error={"code": "57014", "message": "canceling statement due to statement timeout"}))
    assert raised.value.code == ACCOUNTING_METHOD_UNREADABLE
    assert raised.value.reason == "read_failed"

  def test_refuses_a_missing_row_from_maybe_single_null_data_and_from_single_pgrst116(self) -> None:
    for read in [
      SettingsRead(data=None),
      SettingsRead(data=None, error={"code": "PGRST116", "message": "JSON object requested, multiple (or no) rows returned"}),
      SettingsRead(data=None, error=NoResultFound("No row was found when one was required")),
    ]:
      with pytest.raises(AccountingMethodUnavailableError) as raised:
        require_accounting_method(read)
      assert raised.value.code == ACCOUNTING_METHOD_MISSING
      assert raised.value.reason == "missing"

  def test_refuses_a_row_read_without_the_column_and_a_value_outside_the_two_methods(self) -> None:
    with pytest.raises(AccountingMethodUnavailableError):
      require_accounting_method(SettingsRead(data={"entity_type": "aktiebolag"}))
    with pytest.raises(AccountingMethodUnavailableError):
      parse_accounting_method("kontant")
    with pytest.raises(AccountingMethodUnavailableError):
      parse_accounting_method("")


class TestCheckAccountingMethod:
  def test_answers_a_result_for_the_paths_that_return_refusals(self) -> None:
    ok = check_accounting_method(SettingsRead(data={"accounting_method": "cash"}))
    assert (ok.ok, ok.accounting_method) == (True, "cash")
    refused = check_accounting_method(SettingsRead(data=None, error={"message": "connection reset"}))
    assert refused.ok is False
    assert refused.code == ACCOUNTING_METHOD_UNREADABLE
    assert refused.details == {"reason": "read_failed"}


class TestRegistry:
  @STRUCTURED_ERRORS_AT_PIN
  def test_registers_both_codes_an_unreadable_method_is_retryable_a_missing_one_is_not(self) -> None:
    unreadable = get_error_entry(ACCOUNTING_METHOD_UNREADABLE)
    assert unreadable is not None
    assert (unreadable.http_status, unreadable.retryable) == (503, True)
    missing = get_error_entry(ACCOUNTING_METHOD_MISSING)
    assert missing is not None
    assert missing.http_status == 409
    assert missing.retryable is None

  @STRUCTURED_ERRORS_AT_PIN
  def test_a_thrown_refusal_reaches_rest_and_mcp_as_its_own_code_with_the_swedish_message(self) -> None:
    structured = get_structured_error(AccountingMethodUnavailableError("read_failed", "connection reset"))
    assert structured.code == ACCOUNTING_METHOD_UNREADABLE
    assert structured.retryable is True
    entry = get_error_entry(ACCOUNTING_METHOD_UNREADABLE)
    assert entry is not None
    assert structured.message_sv == entry.message_sv


@pytest.mark.asyncio
class TestDriverErrors:
  async def test_a_failed_read_carries_the_servers_sentence_not_the_drivers_wrapping(self, session: AsyncSession) -> None:
    with pytest.raises(DBAPIError) as failed:
      async with session.begin_nested():
        await session.execute(text("SELECT accounting_method FROM company_settings WHERE company_id = 'not-a-uuid'"))
    with pytest.raises(AccountingMethodUnavailableError) as raised:
      require_accounting_method(SettingsRead(data=None, error=failed.value))
    assert raised.value.reason == "read_failed"
    assert "[SQL:" not in str(raised.value)
    assert 'invalid input syntax for type uuid: "not-a-uuid"' in str(raised.value)
