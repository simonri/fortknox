"""How far a kronor figure may sit from a foreign document and still be its settlement (src/lib/bookkeeping/fx-settlement.ts,
bookkeeping.api.14).

Stub (PLAN 4.10) for platform.tests.09 (tests/pg/ore-settlement-residual-parity): bookkeeping.api.14 ports the module.
FX_SAME_DOCUMENT_LIMIT is a typed owner value (RULINGS 1), pinned to the TS by
tests/integrity/test_pg_ore_settlement_residual_parity.py.
"""

from api.common.port_stub import PortStub
from api.money import Number

FX_SAME_DOCUMENT_LIMIT = 0.1


def fx_deviation_too_large(sek: Number, booked_sek: Number) -> bool:
  """fx-settlement.ts fxDeviationTooLarge: whether a SEK figure is too far from the SEK booked to be this document at
  another rate, counted in whole öre."""
  raise PortStub("src/lib/bookkeeping/fx-settlement.ts:fxDeviationTooLarge")
