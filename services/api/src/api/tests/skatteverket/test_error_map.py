"""Port of src/extensions/general/skatteverket/__tests__/error-map.test.ts."""

import pytest
from api.common.structured_errors import get_error_entry
from api.skatteverket.auth_error import SkvAuthErrorCode
from api.skatteverket.error_map import StructuredSkvError, skv_auth_code_to_structured


@pytest.mark.parametrize("code", ["NOT_CONNECTED", "SESSION_EXPIRED", "REFRESH_EXHAUSTED", "TOKEN_REVOKED", "TOKEN_CORRUPTED", "MISSING_SCOPE"])
def test_a_dead_connection_is_not_connected(code: SkvAuthErrorCode) -> None:
  assert skv_auth_code_to_structured(code) == StructuredSkvError("SKATTEVERKET_NOT_CONNECTED", 401)


@pytest.mark.parametrize("code", ["BEHORIGHET_SAKNAS", "ACCESS_DENIED"])
def test_a_missing_authorization_is_access_denied(code: SkvAuthErrorCode) -> None:
  assert skv_auth_code_to_structured(code) == StructuredSkvError("SKATTEVERKET_ACCESS_DENIED", 403)


def test_rate_limited_is_a_429() -> None:
  assert skv_auth_code_to_structured("RATE_LIMITED") == StructuredSkvError("SKATTEVERKET_RATE_LIMITED", 429)


@pytest.mark.parametrize("code", ["SKATTEVERKET_NOT_CONNECTED", "SKATTEVERKET_ACCESS_DENIED", "SKATTEVERKET_RATE_LIMITED", "EXTENSION_DISABLED"])
def test_every_mapped_code_is_in_the_registry(code: str) -> None:
  assert get_error_entry(code) is not None
