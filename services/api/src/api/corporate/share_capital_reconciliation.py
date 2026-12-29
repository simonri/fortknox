"""The aktiebok against the company settings (port of src/lib/bolaget/reconcile.ts): the number of shares the
register holds against company_settings.antal_aktier (the figure the annual report's aktiekapital note prints, ÅRL 5:34 as the
settings say). A mismatch is a warning: either the register lacks an entry or the settings are stale, and only a person knows."""

from typing import Literal, TypedDict

from api.money import Number, round_ore, to_double

type ShareCapitalStatus = Literal["match", "mismatch", "settings_empty", "register_empty", "both_empty"]


class ShareCapitalReconciliation(TypedDict):
  status: ShareCapitalStatus
  register_shares: int
  settings_shares: int | None
  aktiekapital: Number | None
  # aktiekapital / antal aktier, when both are known (never stored).
  kvotvarde: Number | None


def reconcile_with_settings(register_shares: int, *, aktiekapital: Number | None, antal_aktier: int | None) -> ShareCapitalReconciliation:
  settings_shares = antal_aktier if antal_aktier and antal_aktier > 0 else None
  status: ShareCapitalStatus
  if register_shares == 0:
    status = "both_empty" if settings_shares is None else "register_empty"
  elif settings_shares is None:
    status = "settings_empty"
  else:
    status = "match" if settings_shares == register_shares else "mismatch"
  return {
    "status": status,
    "register_shares": register_shares,
    "settings_shares": settings_shares,
    "aktiekapital": aktiekapital,
    "kvotvarde": round_ore(to_double(aktiekapital) / settings_shares) if aktiekapital and settings_shares else None,
  }
