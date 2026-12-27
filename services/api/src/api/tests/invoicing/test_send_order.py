"""Port of src/lib/invoices/__tests__/send-order-rollout.test.ts (4) and of send-order.test.ts' two settings schema cases;
its other 21 run in the browser (apps/web/src/lib/invoices/send-order.test.ts)."""

from typing import Any

import pytest
from api.common.api_schemas.settings import UpdateSettingsSchema
from api.common.zod import safe_parse
from api.invoices.rollouts import is_send_order_setup_enabled, send_order_rollout
from api.settings import settings


class TestSendOrderSetupRollout:
  @staticmethod
  def _listed(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setattr(settings, "INVOICE_SEND_ORDER_USER_IDS", value)

  def test_is_nobody_when_the_list_is_unset_or_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
    assert type(settings).model_fields["INVOICE_SEND_ORDER_USER_IDS"].default == ""
    for empty in ("", "  "):
      self._listed(monkeypatch, empty)
      assert send_order_rollout() == []
      assert is_send_order_setup_enabled("user-1") is False

  def test_is_everyone_for_a_star(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self._listed(monkeypatch, "*")
    assert is_send_order_setup_enabled("user-1") is True

  def test_is_the_listed_users_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self._listed(monkeypatch, "User-1, user-2,,user-1")
    assert send_order_rollout() == ["user-1", "user-2"]
    assert is_send_order_setup_enabled("USER-2") is True
    assert is_send_order_setup_enabled("user-3") is False

  def test_is_nobody_without_a_user(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self._listed(monkeypatch, "*")
    assert is_send_order_setup_enabled(None) is False
    assert is_send_order_setup_enabled("") is False


class TestInvoiceSendOrderInTheSettingsSchema:
  @staticmethod
  def _accepts(body: dict[str, Any]) -> bool:
    return safe_parse(UpdateSettingsSchema, body).success

  def test_accepts_a_valid_order_and_null(self) -> None:
    assert self._accepts({"invoice_send_order": ["kivra", "email"]})
    assert self._accepts({"invoice_send_order": None})
    assert self._accepts({})

  @pytest.mark.parametrize("value", [["fax"], ["email", "email"], [], "email"])
  def test_refuses_an_unknown_way_a_duplicate_and_an_empty_list(self, value: Any) -> None:
    assert not self._accepts({"invoice_send_order": value})
