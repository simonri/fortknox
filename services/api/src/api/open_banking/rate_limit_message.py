"""What a person or an agent is told when the bank rate-limits a consent (port of
src/extensions/general/enable-banking/lib/rate-limit-message.ts, ported early by banking.api.03). The cooldown itself
lives in sync_lease; the wording is the one every bank sync door uses (api.transactions.sync_hold_message).
"""

from api.transactions.sync_hold_message import rate_limit_messages, retry_after_seconds

__all__ = ["rate_limit_messages", "retry_after_seconds"]
