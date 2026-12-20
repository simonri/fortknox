"""How a purchase without underlag is shown (src/lib/inkorg/missing.ts, documents.api.07): the server half, the name
portal_service stores a supplier portal under. The whole file is on the web, apps/web/src/lib/inkorg/missing.ts.
"""

from collections.abc import Mapping
from typing import Any, TypedDict

from api.common.zod import js_trim
from api.documents.inkorg_names import readable_name
from api.parties.vendor_marks import VendorKey, vendor_key_for, vendor_look


class PurchaseDisplay(TypedDict):
  name: str | None
  vendor: VendorKey | None
  bankText: str | None


def _trimmed(value: object) -> str | None:
  """`value?.trim() || null`."""
  return (js_trim(value) or None) if isinstance(value, str) else None


def purchase_display(purchase: Mapping[str, Any]) -> PurchaseDisplay:
  """Who it was (the bank's merchant name, else the vendor its text names, else the text itself), the vendor for its
  mark, and the bank's text when it says something the name does not. The name is set as a person reads it; the bank
  text stays as the bank wrote it."""
  merchant = _trimmed(purchase.get("merchant_name"))
  text = _trimmed(purchase.get("description"))
  vendor = vendor_key_for(merchant)
  if vendor is None:
    vendor = vendor_key_for(text)
  title = None
  if merchant is None and vendor:
    look = vendor_look(vendor)
    title = look["title"] if look else None
  name = readable_name(merchant if merchant is not None else title if title is not None else text)
  says_the_name = text is not None and name is not None and text.lower() == name.lower()
  return {"name": name, "vendor": vendor, "bankText": text if text and not says_the_name else None}
