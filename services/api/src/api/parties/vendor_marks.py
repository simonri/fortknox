"""Known vendors' marks and own spellings (src/lib/vendor-marks, parties.api.05).

Stubs (PLAN 4.10): parties.api.05 ports the marks; documents.api.07 needs them for the server half of the Inkorg's
purchase names (api.documents.inkorg_missing.purchase_display, api.documents.inkorg_names.readable_name), which
portal_service names a supplier portal by. VENDOR_KEYS is the typed stub value (RULINGS 1), empty until then: a name
learns no vendor's own spelling. vendor_key_for and vendor_look raise.
"""

from typing import TypedDict

from api.common.port_stub import PortStub

type VendorKey = str


class VendorLook(TypedDict):
  """How a known vendor is shown, as far as the Inkorg's names read it."""

  title: str


VENDOR_KEYS: tuple[VendorKey, ...] = ()


def vendor_key_for(text: str | None) -> VendorKey | None:
  """vendorKeyFor: the known vendor a bank text or a name names, or None."""
  raise PortStub("src/lib/vendor-marks/match.ts:vendorKeyFor")


def vendor_look(key: VendorKey) -> VendorLook | None:
  """vendorLook: the vendor's mark or monogram, with its own title."""
  raise PortStub("src/lib/vendor-marks/index.ts:vendorLook")
