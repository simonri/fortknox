"""Customer services (src/lib/customers): the personnummer shape, mask and protection helpers, the delete guard and
the default payment terms. Other modules import them from here."""

from api.customers.default_payment_terms import resolve_default_payment_terms
from api.customers.delete_guard import CustomerDeleteCheck, CustomerDependents, check_customer_deletable, customer_delete_blocker
from api.customers.mask_personal_number import (
  PERSONAL_NUMBER_INPUT_RE,
  PERSONAL_NUMBER_MASK_RE,
  PERSONAL_NUMBER_PLAINTEXT_RE,
  UNDECRYPTABLE_PERSONAL_NUMBER_MASK,
  customer_list_identifier,
  is_masked_personal_number,
  mask_customer_personal_number,
)
from api.customers.personal_number_shape import (
  is_personal_number_org_number_disallowed,
  looks_like_swedish_personal_number,
  normalize_rerouted_personal_number,
  org_number_holds_personal_number,
  org_number_is_personal_identifier,
  personal_number_digits,
)
from api.customers.protect_personal_number import (
  encrypt_customer_personal_number,
  mask_customer_row,
  mask_embedded_customer,
  mask_stored_customer_personal_number,
  reveal_stored_customer_personal_number,
)

__all__ = [
  "PERSONAL_NUMBER_INPUT_RE",
  "PERSONAL_NUMBER_MASK_RE",
  "PERSONAL_NUMBER_PLAINTEXT_RE",
  "UNDECRYPTABLE_PERSONAL_NUMBER_MASK",
  "CustomerDeleteCheck",
  "CustomerDependents",
  "check_customer_deletable",
  "customer_delete_blocker",
  "customer_list_identifier",
  "encrypt_customer_personal_number",
  "is_masked_personal_number",
  "is_personal_number_org_number_disallowed",
  "looks_like_swedish_personal_number",
  "mask_customer_personal_number",
  "mask_customer_row",
  "mask_embedded_customer",
  "mask_stored_customer_personal_number",
  "normalize_rerouted_personal_number",
  "org_number_holds_personal_number",
  "org_number_is_personal_identifier",
  "personal_number_digits",
  "resolve_default_payment_terms",
  "reveal_stored_customer_personal_number",
]
