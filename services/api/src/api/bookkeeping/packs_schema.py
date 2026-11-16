"""The konteringspaket (pack) contract's enums (port of lib/packs/schema.ts, in part: PACK_CATEGORIES,
PACK_ENTITY_TYPES and PACK_LINE_TYPES, ported early by bookkeeping.api.03 for booking-template-schemas.ts; the pack
and line schemas, PACK_SLUG_RE and the rest stay with bookkeeping.api.12).

`booking_template_library`'s CHECK constraints mirror these values.
"""

from typing import Literal, get_args

type PackCategory = Literal["eu_trade", "tax_account", "private_transfer", "salary", "representation", "year_end", "vat", "financial", "other"]
type PackEntityType = Literal["all", "enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening"]
type PackLineType = Literal["business", "vat", "settlement"]

PACK_CATEGORIES: tuple[PackCategory, ...] = get_args(PackCategory.__value__)
PACK_ENTITY_TYPES: tuple[PackEntityType, ...] = get_args(PackEntityType.__value__)
PACK_LINE_TYPES: tuple[PackLineType, ...] = get_args(PackLineType.__value__)
