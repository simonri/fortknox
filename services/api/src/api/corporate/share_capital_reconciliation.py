"""The aktiebok against the company settings (src/lib/bolaget/reconcile.ts, value stub until corporate.api.04): the shape the
årsredovisning's completeness check reads."""

from typing import Literal, TypedDict

from api.money import Number

type ShareCapitalStatus = Literal["match", "mismatch", "settings_empty", "register_empty", "both_empty"]


class ShareCapitalReconciliation(TypedDict):
  status: ShareCapitalStatus
  register_shares: int
  settings_shares: int | None
  aktiekapital: Number | None
  # aktiekapital / antal aktier, when both are known (never stored).
  kvotvarde: Number | None
