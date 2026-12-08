"""Natural keys for event_log rows that more than one writer can produce (event_log.dedupe_key, unique); port of
src/lib/events/dedupe-key.ts.

journal_entry.committed is written by commit_entry inside the transaction that posts the verifikat, and again by the
event-bus handler after the emit. Both use the key below, so the handler's write is a no-op for an entry the engine
posted and still lands for an entry posted another way. The SQL side builds the same string:
'journal_entry.committed:' || id. Change both together. A leaf module.
"""

DEDUPED_EVENT_TYPES: frozenset[str] = frozenset({"journal_entry.committed"})
"""Event types whose event_log row carries a dedupe_key."""


def event_dedupe_key(event_type: str, entity_id: str | None) -> str | None:
  """The row's natural key, or None when the type is not deduped or has no entity."""
  if not entity_id or event_type not in DEDUPED_EVENT_TYPES:
    return None
  return f"{event_type}:{entity_id}"
