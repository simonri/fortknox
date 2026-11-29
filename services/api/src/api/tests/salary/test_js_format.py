"""js_to_fixed against Number.prototype.toFixed (values checked in Node), and the AGI size refusal that prints with it."""

import pytest
from api.salary.agi import xml_generator
from api.salary.agi.xml_generator import AGIPayloadTooLargeError
from api.salary.js_format import js_to_fixed


class TestJsToFixed:
  @pytest.mark.parametrize(
    ("value", "digits", "expected"),
    [
      (105119744 / (1024 * 1024), 1, "100.3"),  # exactly 100.25: toFixed rounds the half up, Python's format to even
      (15.25, 1, "15.3"),
      (1.005, 2, "1.00"),  # the double is just below 1.005
      (-0.001, 1, "-0.0"),
      (-0.0, 2, "0.00"),
      (-2.5, 0, "-3"),
      (20.81, 2, "20.81"),
      (1e21, 2, "1e+21"),
    ],
  )
  def test_matches_node(self, value: float, digits: int, expected: str) -> None:
    assert js_to_fixed(value, digits) == expected


class TestAgiPayloadSize:
  def test_an_exact_half_megabyte_size_rounds_up_as_to_fixed_does(self) -> None:
    xml = "x" * 105119744  # 100.25 MB, over the 100 MB test ceiling
    with pytest.raises(AGIPayloadTooLargeError) as err:
      xml_generator._assert_payload_size(xml)
    assert str(err.value).startswith("AGI XML är för stort (100.3 MB). Skatteverkets gräns för denna miljö är 100 MB ")
    assert err.value.size_bytes == 105119744
