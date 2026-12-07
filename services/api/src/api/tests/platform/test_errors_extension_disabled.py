"""Port of src/lib/errors/__tests__/extension-disabled.test.ts.

EXTENSION_DISABLED is raised for several opt-in features (bank sync, the Inkorg's partner door, Skatteverket), so its
registry copy names none of them. A raiser that knows the feature says so in details (and the Skatteverket extension
in its own Swedish message, which passes through).
"""

import re

from api.common.error_messages import get_error_message
from api.common.structured_errors import get_error_entry
from api.tests.platform.errors_at_pin import at_pin


class TestExtensionDisabled:
  @at_pin("EXTENSION_DISABLED's generic copy")
  def test_has_generic_copy_in_both_languages_and_stays_a_503(self) -> None:
    found = get_error_entry("EXTENSION_DISABLED")
    assert found is not None
    assert (found.http_status, found.message_sv, found.message_en) == (
      503,
      "Funktionen är inte aktiverad i den här installationen.",
      "This feature is not enabled on this installation.",
    )
    assert not re.search("skatteverket", f"{found.message_sv} {found.message_en}", re.I)

  @at_pin("EXTENSION_DISABLED's generic copy")
  def test_lets_a_raisers_own_swedish_message_through_and_falls_back_to_the_generic_copy_otherwise(self) -> None:
    # The response envelope a client reads ({ error: { code, message } }).
    own = {"error": {"code": "EXTENSION_DISABLED", "message": "Skatteverket-integrationen är inte aktiverad i denna miljö."}}
    assert get_error_message(own) == "Skatteverket-integrationen är inte aktiverad i denna miljö."
    generic = {"error": {"code": "EXTENSION_DISABLED", "message": "extension not registered"}}
    assert get_error_message(generic) == "Funktionen är inte aktiverad i den här installationen."
