"""Library templates in the static BookingTemplate shape (port of lib/bookkeeping/template-library.ts, in part).

Ported early by bookkeeping.api.07 for the booking proposal: LIBRARY_TEMPLATE_PREFIX and isLibraryTemplateId. The
rest of template-library.ts stays with bookkeeping.api.08.
"""

LIBRARY_TEMPLATE_PREFIX = "library:"
"""Prefix for library template ids when they are mapped into the static BookingTemplate shape the picker uses."""


def is_library_template_id(template_id: str) -> bool:
  return template_id.startswith(LIBRARY_TEMPLATE_PREFIX)
