"""src/lib/invoices/email-recipients.ts and customer-greeting-name.ts (ported early by invoicing.api.01): the
recipient lists, Reply-To and greeting of customer-facing invoice mail."""

import re
from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

MAX_INVOICE_EMAIL_RECIPIENTS = 20
MAX_INVOICE_EMAIL_COPY_RECIPIENTS = MAX_INVOICE_EMAIL_RECIPIENTS - 1
EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
"""`/^[^\\s@]+@[^\\s@]+\\.[^\\s@]+$/`; match with `is_email` (Python's `$` also matches before a final newline)."""


def is_email(address: str) -> bool:
  return EMAIL_PATTERN.fullmatch(address) is not None


def resolve_invoice_reply_to(settings: Mapping[str, Any], sender_email: str | None = None) -> str | None:
  """The configured reply address, then the company email, then the address of the user who triggered the send; None
  when none is a valid address (the templates then leave out the "Svara direkt på detta mejl" line)."""
  for candidate in (settings.get("invoice_email_reply_to"), settings.get("email"), sender_email):
    address = candidate.strip() if isinstance(candidate, str) else None
    if address and is_email(address):
      return address
  return None


class ResolvedInvoiceEmailRecipients(TypedDict):
  to: list[str]
  cc: list[str]
  bcc: list[str]


def invoice_email_recipient_count(recipients: Mapping[str, Sequence[str]]) -> int:
  return len(recipients["to"]) + len(recipients["cc"]) + len(recipients["bcc"])


def exceeds_invoice_email_recipient_limit(recipients: Mapping[str, Sequence[str]]) -> bool:
  return invoice_email_recipient_count(recipients) > MAX_INVOICE_EMAIL_RECIPIENTS


def _key(address: str) -> str:
  return address.strip().lower()


def _unique(addresses: Sequence[str], used: set[str]) -> list[str]:
  result: list[str] = []
  for raw in addresses:
    address = raw.strip()
    key = _key(address)
    if not key or key in used:
      continue
    used.add(key)
    result.append(address)
  return result


def resolve_invoice_email_recipients(
  *,
  to: str | Sequence[str],
  configured_cc: Sequence[str] | None = None,
  configured_bcc: Sequence[str] | None = None,
  customer_cc: Sequence[str] | None = None,
  customer_bcc: Sequence[str] | None = None,
  additional_cc: Sequence[str] | None = None,
  additional_bcc: Sequence[str] | None = None,
) -> ResolvedInvoiceEmailRecipients:
  """The exact recipient lists submitted to the provider: only configured addresses are copied, de-duplicated with To
  taking precedence over CC and CC over BCC."""
  used: set[str] = set()
  raw_to = [to] if isinstance(to, str) else list(to)
  to_list = _unique(raw_to, used)
  cc = _unique([*(configured_cc or []), *(customer_cc or []), *(additional_cc or [])], used)
  bcc = _unique([*(configured_bcc or []), *(customer_bcc or []), *(additional_bcc or [])], used)
  return {"to": to_list, "cc": cc, "bcc": bcc}


def find_additional_invoice_recipient_collisions(
  *,
  to: str | Sequence[str],
  configured_cc: Sequence[str] | None = None,
  configured_bcc: Sequence[str] | None = None,
  customer_cc: Sequence[str] | None = None,
  customer_bcc: Sequence[str] | None = None,
  additional_cc: Sequence[str] | None = None,
  additional_bcc: Sequence[str] | None = None,
) -> list[dict[str, str]]:
  """Explicit per-send recipients that deterministic To/CC/BCC precedence would silently move or omit."""
  occupied: dict[str, str] = {}
  for address in [to] if isinstance(to, str) else list(to):
    key = _key(address)
    if key:
      occupied[key] = "to"
  for source, addresses in (
    ("configured_cc", configured_cc),
    ("customer_cc", customer_cc),
    ("configured_bcc", configured_bcc),
    ("customer_bcc", customer_bcc),
  ):
    for address in addresses or []:
      key = _key(address)
      if key and key not in occupied:
        occupied[key] = source
  collisions: list[dict[str, str]] = []
  for field, addresses in (("additional_cc", additional_cc), ("additional_bcc", additional_bcc)):
    for address in addresses or []:
      key = _key(address)
      if not key:
        continue
      conflict = occupied.get(key)
      if conflict:
        collisions.append({"address": address.strip(), "field": field, "conflicts_with": conflict})
        continue
      occupied[key] = field
  return collisions


def parse_invoice_recipient_text(value: str) -> list[str]:
  return _unique(re.split(r"[\n,;]+", value), set())


# ── customer-greeting-name.ts ──

_JS_WS = re.compile("[\\t\\n\\v\\f\\r \\u00a0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000\\ufeff]+")


def _js_trim(value: str) -> str:
  return value.strip(" \t\n\v\f\r                 　﻿")


def _first_token(value: str | None) -> str:
  trimmed = _js_trim(value or "")
  if not trimmed:
    return ""
  comma = trimmed.find(",")
  if comma > 0:
    before = _JS_WS.split(_js_trim(trimmed[:comma]))
    after = [t for t in _JS_WS.split(_js_trim(trimmed[comma + 1 :])) if t]
    if len(before) == 1 and after:
      return re.sub(r"[,;:]+$", "", after[0])
  return re.sub(r"[,;:]+$", "", _JS_WS.split(trimmed)[0])


def customer_greeting_name(customer: Mapping[str, Any]) -> str:
  """The name a customer mail greets ("Hej Erik,"): the contact person's first name, an individual's first name, or
  a business's name."""
  contact = _first_token(customer.get("contact_person"))
  if contact:
    return contact
  name = _js_trim(customer.get("name") or "")
  if customer.get("customer_type") == "individual":
    return _first_token(name)
  return name
