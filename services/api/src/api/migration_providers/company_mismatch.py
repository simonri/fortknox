"""The sentence a user reads when valid provider credentials open another company than the one being imported into
(port of src/extensions/general/arcim-migration/lib/company-mismatch-message.ts, ported early by import_export.api.02).

It names the company the connection opened and gives both ways out. The common case is a bookkeeper bringing in a client
company while still standing in their own: choosing again at the provider can never help them, they add the company
first and connect from there. The registry entry stays the fallback for an envelope without these facts.
"""

from api.common.invariants.org_number import format_org_number_display
from api.common.js_error import js_trim
from api.migration_providers.provider_client import ProviderCompanyMismatchError


def company_mismatch_messages(facts: ProviderCompanyMismatchError) -> tuple[str, str]:
  """The Swedish and the English sentence."""
  actual = format_org_number_display(facts.actual_org_number)
  expected = format_org_number_display(facts.expected_org_number)
  name = js_trim(facts.actual_company_name or "") or None
  opened_sv = f"{name} (org.nr {actual})" if name else f"ett annat företag (org.nr {actual})"
  opened_en = f"{name} (org. no. {actual})" if name else f"another company (org. no. {actual})"
  return (
    f"Anslutningen gäller {opened_sv}, inte företaget du importerar till (org.nr {expected}). "
    + f"Ska {name or 'det företaget'} flyttas till Fortknox? Välj då Lägg till företag i företagsmenyn "
    + "(klicka på företagsnamnet) och anslut därifrån. Annars: anslut igen och välj rätt företag.",
    f"The connection opened {opened_en}, not the company you are importing into (org. no. {expected}). "
    + f"To move {name or 'that company'} to Fortknox, choose Add company in the company menu "
    + "(click the company name) and connect from there. Otherwise, connect again and pick the right company.",
  )
