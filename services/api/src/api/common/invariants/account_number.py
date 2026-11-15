"""BAS account number shape (port of lib/invariants/account-number.ts, ported early by platform.api.02)."""

from api.common.zod import compile_js_regex

ACCOUNT_NUMBER_RE = r"^\d{4}$"
ACCOUNT_NUMBER_MESSAGE = "Kontonummer måste vara 4 siffror"
_ACCOUNT_NUMBER = compile_js_regex(ACCOUNT_NUMBER_RE)


def is_account_number(raw: str | None) -> bool:
  return isinstance(raw, str) and _ACCOUNT_NUMBER.search(raw) is not None


def account_class(raw: str | None) -> int | None:
  if raw is None or not is_account_number(raw):
    return None
  return int(raw[0])
