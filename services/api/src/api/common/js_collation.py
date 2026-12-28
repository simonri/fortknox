"""`Intl.Collator().compare` / `localeCompare` as a sort key, for the ASCII strings the ports order (ids, ISO timestamps, versions):
CLDR's root order puts punctuation before symbols before digits before letters, and case only breaks ties, lower case first.
Text people wrote is ordered by api.parties.collation instead."""

_ROOT_ORDER = " _-,;:!?.'\"()[]{}@*/\\&#%`^+<=>|~$0123456789abcdefghijklmnopqrstuvwxyz"
_PRIMARY = {ord(ch): index for index, ch in enumerate(_ROOT_ORDER)}


def root_collation_key(value: str) -> tuple[str, str]:
  return value.lower().translate(_PRIMARY), value.swapcase()
