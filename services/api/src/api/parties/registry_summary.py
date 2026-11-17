"""Parties: the register's facts as one summary (port of src/lib/parties/registry-summary.ts, ported early by
parties.api.01).

SCB answers with twenty-odd coded columns. Three surfaces need them as a few plain values: the Företagsuppgifter block
on a supplier or customer page, the v1 REST `party` expansion, and the MCP party tool. One reading of the facts, so
the three cannot drift. Pure: facts in, summary out. Summaries are the TS's JSON objects (snake_case keys, as the TS
wrote them).
"""

from collections.abc import Mapping, Sequence
from typing import Any

from api.common.js_regex import js_re
from api.common.zod import js_trim

type Summary = dict[str, Any]
type Contact = dict[str, Any]
type ContactRow = dict[str, Any]

_SPACES = js_re(r"\s+", "g")


def _coded(value: Any) -> Mapping[str, Any] | None:
  # `value && typeof value === 'object'`: an array is an object too.
  if isinstance(value, Mapping):
    return value
  if isinstance(value, list):
    return {}
  return None


def _text(value: Any) -> str | None:
  return js_trim(value) if isinstance(value, str) and js_trim(value) else None


def _registered(value: Any) -> bool | None:
  """Registered under SCB's coding: 1 registered, 3 via representant; 0 never, 9 deregistered."""
  c = _coded(value)
  code = _text(c.get("code") if c is not None else None)
  if code is None:
    return None
  return code in ("1", "2", "3")


def _fact_value(f: Any, key: str, default: Any = None) -> Any:
  return f.get(key, default) if isinstance(f, Mapping) else getattr(f, key, default)


def registry_summary(facts: Sequence[Any]) -> Summary | None:
  """The registry facts of a party as one summary, or None when the register has said nothing. A fact is a mapping
  with field, value, source and (optionally) fetchedAt."""
  scb = [f for f in facts if _fact_value(f, "source") == "registry_scb"]
  if not scb:
    return None

  def get(field: str) -> Any:
    for f in scb:
      if _fact_value(f, "field") == field:
        return _fact_value(f, "value")
    return None

  status = _coded(get("company_status"))
  bolagsverket = _coded(get("bolagsverket_status"))
  industry = _coded(get("industry"))
  seat = get("seat")
  turnover = _coded(get("turnover_band"))
  address = get("postal_address")
  fetched = sorted(d for d in (_fact_value(f, "fetchedAt") for f in scb) if isinstance(d, str) and d)
  fetched_at = fetched[-1] if fetched else None

  seat_text: str | None = None
  if seat or isinstance(seat, list | dict):
    s = seat if isinstance(seat, Mapping) else {}
    parts = [s.get("municipality"), s.get("county")]
    kept = [x for i, x in enumerate(parts) if x and (i == 0 or x != parts[0])]
    seat_text = ", ".join(str(x) for x in kept) or None

  addr = address if isinstance(address, Mapping) else None
  workplaces = get("workplaces")

  return {
    "legal_name": _text(get("legal_name")),
    "legal_form": _text((_coded(get("legal_form")) or {}).get("label")),
    "status": {"label": _text(status.get("label")) or "", "active": _text(status.get("code")) == "1"} if status is not None else None,
    "warning": (_text(bolagsverket.get("label")) or None) if bolagsverket is not None and bolagsverket.get("warning") is True else None,
    "registrations": {"f_tax": _registered(get("f_tax")), "vat": _registered(get("vat_registration")), "employer": _registered(get("employer_registration"))},
    "industry": {"code": _text(industry.get("code")) or "", "label": _text(industry.get("label")) or ""}
    if industry is not None and _text(industry.get("label"))
    else None,
    "seat": seat_text,
    "registered_at": _text(get("registered_at")),
    "active_since": _text(get("active_since")),
    "active_until": _text(get("active_until")),
    "employees_band": _text((_coded(get("employees_band")) or {}).get("label")),
    "turnover": {"band": _text(turnover.get("label")) or "", "year": _text(turnover.get("year"))}
    if turnover is not None and _text(turnover.get("label"))
    else None,
    "workplaces": workplaces if isinstance(workplaces, int | float) and not isinstance(workplaces, bool) else None,
    "contact": {
      "email": _text(get("email")),
      "phone": _text(get("phone")),
      "address": {
        "co": _text(addr.get("co")),
        "street": _text(addr.get("street")),
        "postal_code": _text(addr.get("postal_code")),
        "city": _text(addr.get("city")),
      }
      if addr is not None and (_text(addr.get("street")) or _text(addr.get("postal_code")) or _text(addr.get("city")))
      else None,
    },
    "vat_number": _text(get("vat_number")),
    "fetched_at": fetched_at,
  }


def address_rows_from_registry(address: Mapping[str, Any]) -> dict[str, Any]:
  """How a registry address lands on a supplier or customer row. The c/o line goes first, as Swedish post wants it;
  the street follows."""
  if address.get("co"):
    return {"address_line1": address.get("co"), "address_line2": address.get("street"), "postal_code": address.get("postal_code"), "city": address.get("city")}
  return {"address_line1": address.get("street"), "address_line2": None, "postal_code": address.get("postal_code"), "city": address.get("city")}


def _norm(s: str | None) -> str:
  return js_trim(_SPACES.sub(" ", s or "")).lower()


_ADDRESS_KEYS = ("address_line1", "address_line2", "postal_code", "city")


def contact_fill(row: Mapping[str, Any], now: Mapping[str, Any], before: Mapping[str, Any] | None) -> dict[str, Any]:
  """Which contact fields to write on a row after a fetch. A field is filled when it is empty, or when it still
  carries what the register said last time (the person never touched it) and the register now says something else. A
  value a person typed is never replaced."""
  out: dict[str, Any] = {}

  def untouched(current: str | None, previous: str | None) -> bool:
    return not _norm(current) or (previous is not None and _norm(current) == _norm(previous))

  prev_contact = before or {}
  if now.get("email") and untouched(row.get("email"), prev_contact.get("email")) and _norm(row.get("email")) != _norm(now.get("email")):
    out["email"] = now["email"]
  if now.get("phone") and untouched(row.get("phone"), prev_contact.get("phone")) and _norm(row.get("phone")) != _norm(now.get("phone")):
    out["phone"] = now["phone"]
  if now.get("address"):
    nxt = address_rows_from_registry(now["address"])
    prev = address_rows_from_registry(prev_contact["address"]) if prev_contact.get("address") else None
    address_untouched = all(untouched(row.get(k), prev.get(k) if prev else None) for k in _ADDRESS_KEYS)
    changed = any(_norm(row.get(k)) != _norm(nxt[k]) for k in _ADDRESS_KEYS)
    if address_untouched and changed:
      out.update(nxt)
  return out


def from_registry(row_value: str | None, registry_value: str | None) -> bool:
  """True when the row's value is what the register said: shown as "från SCB"."""
  return bool(_norm(row_value)) and _norm(row_value) == _norm(registry_value)


def list_sv(items: Sequence[str], and_: str) -> str:
  """ "E-post, telefon och adress": a list the way Swedish (or English) joins it."""
  if len(items) <= 1:
    return "".join(items)
  return f"{', '.join(items[:-1])} {and_} {items[-1]}"
