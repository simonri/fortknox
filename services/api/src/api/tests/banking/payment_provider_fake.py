"""The bank payment provider as a test holds it (fakeProvider of src/lib/payments/orders/__tests__/fixtures.ts)."""

from collections.abc import Callable
from typing import Any

from api.transactions.payments import initiation_provider


def provider_error(message: str, error_code: str, retryable: bool, status: int | None = None) -> Exception:
  return initiation_provider.PaymentProviderError(message, error_code, retryable, status)


class Provider:
  """An Open Payments provider that answers what the test gives it (a value, an error to raise, a list answered in order with its last
  one repeated, or an async function of the call) and keeps what it was asked."""

  id = "open_payments"

  def __init__(self, **answers: Any) -> None:
    self.answers = answers
    self.calls: list[tuple[str, tuple[Any, ...]]] = []

  def is_available_for(self, _company_id: Any) -> bool:
    return True

  async def _answer(self, name: str, *args: Any) -> Any:
    self.calls.append((name, args))
    answer = self.answers[name]
    if isinstance(answer, list):
      answer = answer.pop(0) if len(answer) > 1 else answer[0]
    if isinstance(answer, Callable):
      answer = await answer(*args)
    if isinstance(answer, Exception):
      raise answer
    return answer

  async def create_payment(self, *args: Any) -> Any:
    return await self._answer("create_payment", *args)

  async def create_signing_basket(self, *args: Any) -> Any:
    return await self._answer("create_signing_basket", *args)

  async def start_signing(self, *args: Any) -> Any:
    return await self._answer("start_signing", *args)

  async def poll_signing(self, *args: Any) -> Any:
    return await self._answer("poll_signing", *args)

  async def get_bank_capabilities(self, *args: Any) -> Any:
    return await self._answer("get_bank_capabilities", *args)

  async def cancel_payment(self, *args: Any) -> Any:
    return await self._answer("cancel_payment", *args)

  async def get_payment_state(self, *args: Any) -> Any:
    return await self._answer("get_payment_state", *args)

  async def get_company_verification(self, *args: Any) -> Any:
    return await self._answer("get_company_verification", *args)

  async def start_company_verification(self, *args: Any) -> Any:
    return await self._answer("start_company_verification", *args)

  def asked(self, name: str) -> list[tuple[Any, ...]]:
    return [args for called, args in self.calls if called == name]
