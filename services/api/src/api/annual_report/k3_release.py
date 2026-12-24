"""Whether a K3 årsredovisning is released (src/lib/bokslut/arsredovisning/k3-release.ts)."""

from api.common.public_flags import flag_enabled
from api.companies.entity_type import has_k3_arsredovisning_document, is_entity_type
from api.settings import settings


def k3_arsredovisning_enabled() -> bool:
  """Whether a K3 årsredovisning for a mindre aktiebolag may be locked, signed and filed on paper. Off by default: until an
  accountant has reviewed the document every K3 report is a granskningsutkast (AR-K3-DRAFT-ONLY), watermarked, and the paper
  package is not offered.

  On (FORTKNOX_K3_ARSREDOVISNING_ENABLED=true): the K3 document is checked against the disclosure matrix and the K3 scope
  checks instead, and a report that passes them can be locked, BankID-signed and filed on paper. Digital filing of K3 is a
  separate gate (capabilities.py)."""
  return flag_enabled(settings.K3_ARSREDOVISNING_ENABLED)


def k3_document_covers_form(entity_type: str) -> bool:
  """Whether the K3 document is built for the form (the profile's k3 document): the aktiebolag today. Its equity
  specification, förvaltningsberättelse and disclosure matrix follow ABL and the mindre aktiebolag. An ekonomisk förening needs
  its own equity posts (ÅRL 3 kap. 10 b §) and a bostadsrättsförening kapitel 38 (its key ratios, the kapitel 38 disclosures and
  a kassaflödesanalys every year), none of which the document carries yet. For any other form the K3 document stays a
  granskningsutkast whatever the release flag says: it is never locked and never offered on paper. An unknown form is never
  covered."""
  return is_entity_type(entity_type) and has_k3_arsredovisning_document(entity_type)


def k3_arsredovisning_released_for(entity_type: str) -> bool:
  """The K3 document is released for this form: the release flag is on and the document covers the form."""
  return k3_arsredovisning_enabled() and k3_document_covers_form(entity_type)
