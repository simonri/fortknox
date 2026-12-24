"""The signer's logon id at a bank that names its user by one besides BankID: Nordea Corporate Netbank (port of
src/lib/bank-feed/psu-authoriser.ts).

The bank list has one Nordea entry (NDEASESS) for Nordea Business and Corporate Netbank alike, and the two cannot be told
apart before the bank answers, so the field is offered, optional, for every Nordea signing: the bank consent and the
payment signing. Typed by the person each time, sent to Connect in the party (psuAuthoriserId), which puts it on the
authorisation calls only; never stored or logged. A second signatory types their own.
"""

import re
from collections.abc import Mapping
from typing import Any

from api.common.zod import js_trim

NORDEA_BIC = "NDEASESS"
"""Nordea's one BIC in the bank list (Business and Corporate Netbank)."""

PSU_AUTHORISER_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
"""The format the contract takes, matched against the whole trimmed value."""

PSU_AUTHORISER_ID_MISSING = "PSU_AUTHORISER_ID_MISSING"
"""The code Connect relays when the bank refused an authorisation for a missing or wrong logon id."""

_NORDEA_NAME = re.compile(r"\bnordea\b", re.IGNORECASE | re.ASCII)


def takes_psu_authoriser_id(bank: Mapping[str, str | None]) -> bool:
  """takesPsuAuthoriserId: whether a bank ({bic?, name?}) takes the logon id: Nordea, by its BIC, or by name where only
  the name is at hand (a payment's paying account knows its bank by name)."""
  bic = bank.get("bic")
  if bic:
    return js_trim(bic).upper() == NORDEA_BIC
  return _NORDEA_NAME.search(bank.get("name") or "") is not None


def normalize_psu_authoriser_id(raw: str | None) -> dict[str, Any]:
  """normalizePsuAuthoriserId: what was typed, trimmed: {ok: True, value: None} when nothing was, {ok: False} when it is
  not the contract's format."""
  trimmed = js_trim(raw or "")
  if not trimmed:
    return {"ok": True, "value": None}
  return {"ok": True, "value": trimmed} if PSU_AUTHORISER_ID_PATTERN.fullmatch(trimmed) else {"ok": False}


def psu_authoriser_id_for(bic: str | None, raw: str | None) -> dict[str, Any]:
  """psuAuthoriserIdFor: the value a party carries for this bank: the typed id at Nordea, None at any other bank (a value
  left over from an earlier pick never reaches it). Refused only when it would be sent and is malformed."""
  if not bic or not takes_psu_authoriser_id({"bic": bic}):
    return {"ok": True, "value": None}
  return normalize_psu_authoriser_id(raw)
