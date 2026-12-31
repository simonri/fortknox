"""The shapes of the Stripe integration (port of src/extensions/general/stripe/types.ts). A stripe_connections row is the
PostgREST-shaped dict api.bookkeeping.rows.pg_row answers."""

MAX_BACKFILL_YEARS = 3
"""How far back an explicit backfill (POST /backfill) may reach. Our own floor, same as Zettle's: far enough to cover the years
anyone still books, short enough that a mistyped year cannot ask for an unbounded scan (the balance transaction list has no
history limit of its own). The company lock date still floors the window inside the sync."""
