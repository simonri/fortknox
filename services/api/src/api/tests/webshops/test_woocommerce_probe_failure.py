"""Ports of src/extensions/general/woocommerce/__tests__/probe-failure.test.ts (6)."""

import re
from typing import Any, get_args

import pytest
from api.woocommerce.api_client import INVALID_STORE_URL_CODE, STORE_FIREWALL_CODE, UNSAFE_STORE_URL_CODE, WooCommerceApiError
from api.woocommerce.probe_failure import WooProbeFailureKind, classify_probe_failure, probe_failure_log_fields, probe_failure_message


class TestClassify:
  def test_names_the_firewall_when_something_in_front_of_woocommerce_refused(self) -> None:
    error = WooCommerceApiError("WooCommerce API 403", 403, STORE_FIREWALL_CODE, {"bodyKind": "html"})
    assert classify_probe_failure(error) == "firewall"

  @pytest.mark.parametrize(
    ("status", "code", "diagnostics", "expected"),
    [
      (401, "woocommerce_rest_authentication_error", {}, "credentials"),
      (403, "woocommerce_rest_cannot_view", {}, "credentials"),
      (404, "rest_no_route", {}, "not_found"),
      (0, UNSAFE_STORE_URL_CODE, {"guardReason": "redirect_blocked"}, "redirect"),
      (0, UNSAFE_STORE_URL_CODE, {"guardReason": "private_address"}, "store_url"),
      (0, INVALID_STORE_URL_CODE, {}, "store_url"),
      (0, None, {}, "unreachable"),
      (503, None, {}, "unreachable"),
      (400, "woocommerce_rest_invalid_param", {}, "unknown"),
    ],
  )
  def test_separates_a_refused_key_a_missing_api_a_redirect_a_bad_address_and_a_dead_host(
    self, status: int, code: str | None, diagnostics: dict[str, Any], expected: WooProbeFailureKind
  ) -> None:
    assert classify_probe_failure(WooCommerceApiError("x", status, code, diagnostics)) == expected

  def test_another_error_is_unknown(self) -> None:
    assert classify_probe_failure(RuntimeError("boom")) == "unknown"


class TestMessage:
  @pytest.mark.parametrize("kind", get_args(WooProbeFailureKind))
  def test_has_swedish_and_english_copy_for_every_cause_without_em_or_en_dashes(self, kind: WooProbeFailureKind) -> None:
    copy = probe_failure_message(kind)
    assert min(len(copy["sv"]), len(copy["en"])) > 20
    assert re.search("[\u2013\u2014]", copy["sv"] + copy["en"]) is None

  def test_tells_the_merchant_what_to_allow_when_a_firewall_blocked_us(self) -> None:
    copy = probe_failure_message("firewall")
    assert "/wp-json/wc/v3/" in copy["sv"]
    assert "Fortknox-WooCommerce" in copy["sv"]
    assert "/wp-json/wc/v3/" in copy["en"]


class TestLogFields:
  def test_carries_status_code_and_response_diagnostics_for_the_log_line(self) -> None:
    diagnostics = {"bodyKind": "html", "server": "cloudflare", "cfRay": "abc-ARN", "htmlTitle": "Just a moment...", "queryAuth": False}
    error = WooCommerceApiError("WooCommerce API 403", 403, STORE_FIREWALL_CODE, diagnostics)
    assert probe_failure_log_fields(error) == {
      "kind": "firewall",
      "message": "WooCommerce API 403",
      "status": 403,
      "wooCode": STORE_FIREWALL_CODE,
      **diagnostics,
    }

  def test_handles_a_non_api_error(self) -> None:
    assert probe_failure_log_fields(RuntimeError("boom")) == {"kind": "unknown", "message": "boom"}
