"""Values of the pending-operation (Godkännanden) doors that lib/api/schemas.ts reads at the f55bc8614 pin:
PERSON_REJECTION_CATEGORIES (lib/pending-operations/rejection-categories.ts) and BULK_IDS_MAX with
SHARED_ACKNOWLEDGMENT_GROUPS (lib/pending-operations/shared-acknowledgment.ts), agent.api.24.

Typed stub, ported early by platform.delta.03 (stubs/platform.csv); the owner ports the two files.
"""

from typing import Literal, get_args

# The categories a person picks when rejecting an operation.
type PersonRejectionCategory = Literal["wrong_category", "wrong_amount", "duplicate", "wrong_period", "other"]
PERSON_REJECTION_CATEGORIES: tuple[PersonRejectionCategory, ...] = get_args(PersonRejectionCategory.__value__)

# The routine high-risk groups one acknowledgment in the bulk dialog covers.
type SharedAcknowledgmentGroup = Literal["bulk_book_create_new", "webshop_order_book"]
SHARED_ACKNOWLEDGMENT_GROUPS: tuple[SharedAcknowledgmentGroup, ...] = get_args(SharedAcknowledgmentGroup.__value__)

# The most ids the bulk routes accept per request.
BULK_IDS_MAX = 100
