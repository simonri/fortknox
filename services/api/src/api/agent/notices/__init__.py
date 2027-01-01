"""Notices: the one model of "something the user relies on is broken or about to break" (port of src/lib/notices).

The sibling of the worklist, which owns actionable bookkeeping work: notices own connection and health state. Every surface
that shows degraded state reads it from here, so the same fact never gets two thresholds. `types` names each category's
pending and done conditions, `categories` detects them, `aggregate` orders them and leaves out what the user dismissed.
"""
