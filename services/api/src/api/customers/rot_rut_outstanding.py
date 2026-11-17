"""rot_rut_customer_outstanding (python_service port of the SQL function, 20260907160400_rot_rut_reclaim_rpc_derive.sql):
what the customer still owes on a ROT/RUT invoice, the helper of apply_rot_rut_reclaim_invoice and
revert_rot_rut_reclaim_invoice (invoicing ports those RPCs and calls this). The SQL was

  GREATEST(0, ROUND((COALESCE(p_total, 0) - COALESCE(p_paid, 0) - COALESCE(p_deduction, 0)
                     + COALESCE(p_reclaimed, 0))::numeric, 2))

Postgres numeric ROUND rounds a half away from zero (ROUND_HALF_UP on Decimal), and GREATEST(0, x) returns the integer
0 when x is negative, so the clamp gives Decimal('0'), not Decimal('0.00'). Parity: tests/parties/test_counterparty_key_pg.py.
"""

from decimal import ROUND_HALF_UP, Decimal

_CENT = Decimal("0.01")


def rot_rut_customer_outstanding(
  total: Decimal | None,
  paid: Decimal | None,
  deduction: Decimal | None,
  reclaimed: Decimal | None,
) -> Decimal:
  """total - paid - deduction + reclaimed (each NULL as 0), rounded to öre, never below 0."""
  raw = (total or Decimal(0)) - (paid or Decimal(0)) - (deduction or Decimal(0)) + (reclaimed or Decimal(0))
  rounded = raw.quantize(_CENT, rounding=ROUND_HALF_UP)
  return Decimal(0) if rounded < 0 else rounded
