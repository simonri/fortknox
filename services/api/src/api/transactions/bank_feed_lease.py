"""The sync lease of an Open Payments connection (src/lib/bank-feed/lease.ts, banking.api.11). Only the age the cron
(bank_feed_cron) plans by is ported so far."""

SYNC_DUE_AFTER_MS = 11 * 60 * 60 * 1000
"""A connection is due for the unattended sync when its last one is older than this."""
