"""Request-body schemas shared by the booking-template routes (port of lib/bookkeeping/booking-template-schemas.ts):
/settings/booking-templates, its {id} and import siblings.

The category / entity_type enums mirror `booking_template_library`'s CHECK constraints via the pack contract. The
line schema is deliberately looser than the pack line schema: user templates may carry both `ratio` and `vat_rate` on
a line, which the pack validator rejects. A line may also carry a dimensions bag, held to the journal lines' own rule
(DimensionsBagSchema); only a cost/revenue line's bag is booked (apply_template).
"""

from typing import Annotated, Literal, TypeAlias

from api.bookkeeping.packs_schema import PackCategory, PackEntityType, PackLineType
from api.common.zod import OMIT, ZNumber, ZodModel, ZString, gte, lte, min_len, regex
from api.dimensions.service import DimensionsBagSchema

# The pack enums under the names the routes use (plain assignments, so each IS the pack alias).
BookingTemplateCategory: TypeAlias = PackCategory  # noqa: UP040
"""BookingTemplateCategorySchema: z.enum(PACK_CATEGORIES)."""
BookingTemplateEntityType: TypeAlias = PackEntityType  # noqa: UP040
"""BookingTemplateEntityTypeSchema: z.enum(PACK_ENTITY_TYPES)."""
BookingTemplateLineType: TypeAlias = PackLineType  # noqa: UP040
"""The line's z.enum(['business', 'vat', 'settlement']), PACK_LINE_TYPES' values."""

BookingTemplateCategorySchema: TypeAlias = PackCategory  # noqa: UP040
BookingTemplateEntityTypeSchema: TypeAlias = PackEntityType  # noqa: UP040


class ImportTemplateLineSchema(ZodModel):
  """BookingTemplateLineSchema.omit({ dimensions: true }): the import route's line. A bag in the file is stripped, not
  judged: the codes are another company's."""

  account: Annotated[ZString, regex(r"^\d{4}$")]
  label: Annotated[ZString, min_len(1)]
  side: Literal["debit", "credit"]
  type: BookingTemplateLineType
  ratio: Annotated[ZNumber, gte(0), lte(10)] = OMIT
  vat_rate: Annotated[ZNumber, gte(0), lte(1)] = OMIT


class BookingTemplateLineSchema(ImportTemplateLineSchema):
  """One line of a user booking template."""

  dimensions: DimensionsBagSchema = OMIT
