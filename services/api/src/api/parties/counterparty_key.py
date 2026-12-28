"""normalize_counterparty_key (python_service port of the SQL function, 20260722070000_normalize_counterparty_key_card_
descriptors.sql). Accounted's SQL was a mirror of normalizeCounterpartyName (lib/bookkeeping/counterparty-templates.ts),
kept in sync by hand and pinned by tests/pg/ledger-usage-stats-rpc.pg.test.ts. Fortknox has one implementation, the
Python port of the TS (api.bookkeeping.counterparty_templates.normalize_counterparty_name), so ports
that key in Python (ledger_key) use this function; get_ledger_usage_stats and get_ledger_deep_context key in SQL, with the
function kept there. The SQL returned '' for NULL. The parity with the SQL body is pinned in
tests/parties/test_counterparty_key_pg.py.
"""

from api.bookkeeping.counterparty_templates import normalize_counterparty_name


def normalize_counterparty_key(raw: str | None) -> str:
  """The counterparty key of a voucher or transaction description ('' for None, as the SQL returned for NULL)."""
  if raw is None:
    return ""
  return normalize_counterparty_name(raw)
