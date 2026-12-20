"""A company's own supplier portals (src/lib/inkorg/portal-service.ts, documents.api.07): add one from a purchase, change
its link, take it away. The rules live here; the doors (/inkorg/portals) only read the request and map the outcome.

  - The supplier is never typed. It is the purchase's own counterparty: the key is the bank row folded the way the
    resolver matches it (portal_key_for), the name is the one the Inkorg shows for the purchase (purchase_display): the
    vendor's own title when its mark is known, else the row's name without the trailing words the same fold drops.
  - Salary, tax and fees have no supplier invoice, and a bank row that names nobody has no supplier: neither gets a
    portal.
  - The link is stored only as the URL rule leaves it (normalize_portal_url).
  - One portal per supplier: adding it again changes its link.

Every query filters by company_id. RLS held the role and the who in Accounted: here the doors' require_write refuses a
viewer, created_by is the signed-in caller the door passes, and an update sets the url alone.

Each write answers the PortalOutcome `{ok: True, data}` or `{ok: False, code}` (INKORG_PORTAL_NOT_FOUND,
INKORG_PORTAL_URL_INVALID, INKORG_PORTAL_PURCHASE_NOT_FOUND, INKORG_PORTAL_NO_SUPPLIER); the list answers the rows.
"""

from collections.abc import Mapping
from typing import Any, Literal, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.counterparty_templates import names_counterparty
from api.common.db_error import db_error
from api.common.js_error import js_slice
from api.common.zod import compile_js_regex, js_trim
from api.documents import repository
from api.documents.core_receipt_matcher import normalize_for_match
from api.documents.inkorg_missing import purchase_display
from api.expenses.receipt_hunt.company_portals import MAX_PORTAL_VENDOR_LENGTH, normalize_portal_url, portal_key_for
from api.expenses.receipt_hunt.select import can_have_email_receipt
from api.parties.collation import sv_key
from api.parties.vendor_marks import vendor_look

type PortalFailureCode = Literal["INKORG_PORTAL_URL_INVALID", "INKORG_PORTAL_PURCHASE_NOT_FOUND", "INKORG_PORTAL_NO_SUPPLIER", "INKORG_PORTAL_NOT_FOUND"]

# Postgres unique_violation: the supplier has a portal already.
UNIQUE_VIOLATION = "23505"

# A company portal as the API answers it, the timestamps as PostgREST wrote them.
_PORTAL_COLUMNS = "id::text AS id, counterparty_key, vendor_name, url, to_json(created_at) #>> '{}' AS created_at, to_json(updated_at) #>> '{}' AS updated_at"

_SPACES = compile_js_regex(r"\s+")


class PortalSupplier(TypedDict):
  key: str
  vendor: str


def _failure(code: PortalFailureCode) -> dict[str, Any]:
  return {"ok": False, "code": code}


async def list_company_portals(session: AsyncSession, company_id: Any) -> list[dict[str, Any]]:
  """Every portal the company added, by supplier name."""
  read = await repository.fetch(session, f"SELECT {_PORTAL_COLUMNS} FROM company_portals WHERE company_id = :c ORDER BY id", {"c": company_id})
  if read.error is not None:
    raise db_error(read.error)
  rank = await sv_key((r["vendor_name"] for r in read.rows), session)
  return sorted(read.rows, key=lambda r: rank(r["vendor_name"]))


def _without_trailing_noise(name: str) -> str:
  """A name without its trailing words that name nobody: a legal form, a payment rail, a card token."""
  words = _SPACES.split(js_trim(name))
  while len(words) > 1 and not normalize_for_match(words[-1]):
    words.pop()
  return " ".join(words)


def portal_supplier_of(purchase: Mapping[str, Any]) -> PortalSupplier | None:
  """The supplier of a purchase as a portal stores it: the key it is matched by and the name it is shown by. None when
  the purchase has no supplier that could keep an invoice behind a login."""
  merchant = purchase.get("merchant_name")
  description = purchase.get("description")
  descriptor = (js_trim(merchant) if isinstance(merchant, str) else "") or (js_trim(description) if isinstance(description, str) else "") or None
  if not descriptor or not can_have_email_receipt(descriptor) or not names_counterparty(descriptor):
    return None
  key = portal_key_for(descriptor)
  display = purchase_display(purchase)
  mark = display["vendor"]
  look = vendor_look(mark) if mark else None
  title = look["title"] if look else None
  name = display["name"]
  vendor = js_trim(js_slice(title if title is not None else (_without_trailing_noise(name) if name else ""), MAX_PORTAL_VENDOR_LENGTH))
  if not key or not vendor:
    return None
  return {"key": key, "vendor": vendor}


async def create_company_portal(session: AsyncSession, company_id: Any, user_id: Any, input_: Mapping[str, Any]) -> dict[str, Any]:
  """Adds the portal for the supplier of the company's purchase `input_["transactionId"]`, or changes its link when
  the supplier has one already."""
  link = normalize_portal_url(input_["url"])
  if not link["ok"]:
    return _failure("INKORG_PORTAL_URL_INVALID")

  read = await repository.fetch(
    session,
    "SELECT id, merchant_name, description FROM transactions WHERE company_id = :c AND id = CAST(:t AS uuid)",
    {"c": company_id, "t": str(input_["transactionId"])},
  )
  if read.error is not None:
    raise db_error(read.error, "company portal: purchase read failed")
  if not read.first:
    return _failure("INKORG_PORTAL_PURCHASE_NOT_FOUND")

  supplier = portal_supplier_of(read.first)
  if not supplier:
    return _failure("INKORG_PORTAL_NO_SUPPLIER")

  created = await repository.fetch(
    session,
    f"""
    INSERT INTO company_portals (company_id, counterparty_key, vendor_name, url, created_by)
    VALUES (:c, :k, :v, :u, :by)
    RETURNING {_PORTAL_COLUMNS}
    """,
    {"c": company_id, "k": supplier["key"], "v": supplier["vendor"], "u": link["url"], "by": user_id},
  )
  if created.error is None:
    return {"ok": True, "data": created.rows[0]}
  if created.error.get("code") != UNIQUE_VIOLATION:
    raise db_error(created.error, "company portal: insert failed")

  # The supplier has a portal already (another tab, another person): the new link is its link now.
  updated = await repository.fetch(
    session,
    f"UPDATE company_portals SET url = :u WHERE company_id = :c AND counterparty_key = :k RETURNING {_PORTAL_COLUMNS}",
    {"u": link["url"], "c": company_id, "k": supplier["key"]},
  )
  if updated.error is not None:
    raise db_error(updated.error, "company portal: update failed")
  if not updated.first:
    return _failure("INKORG_PORTAL_NOT_FOUND")
  return {"ok": True, "data": updated.first}


async def update_company_portal(session: AsyncSession, company_id: Any, portal_id: str, url: str) -> dict[str, Any]:
  """A new link for one of the company's portals; which supplier it is stays."""
  link = normalize_portal_url(url)
  if not link["ok"]:
    return _failure("INKORG_PORTAL_URL_INVALID")
  updated = await repository.fetch(
    session,
    f"UPDATE company_portals SET url = :u WHERE company_id = :c AND id = CAST(:id AS uuid) RETURNING {_PORTAL_COLUMNS}",
    {"u": link["url"], "c": company_id, "id": portal_id},
  )
  if updated.error is not None:
    raise db_error(updated.error, "company portal: update failed")
  if not updated.first:
    return _failure("INKORG_PORTAL_NOT_FOUND")
  return {"ok": True, "data": updated.first}


async def delete_company_portal(session: AsyncSession, company_id: Any, portal_id: str) -> dict[str, Any]:
  """Takes the portal away: its supplier's purchases fall back to the directory, or to no portal."""
  deleted = await repository.fetch(
    session,
    "DELETE FROM company_portals WHERE company_id = :c AND id = CAST(:id AS uuid) RETURNING id::text AS id",
    {"c": company_id, "id": portal_id},
  )
  if deleted.error is not None:
    raise db_error(deleted.error, "company portal: delete failed")
  if not deleted.first:
    return _failure("INKORG_PORTAL_NOT_FOUND")
  return {"ok": True, "data": {"id": deleted.first["id"]}}
