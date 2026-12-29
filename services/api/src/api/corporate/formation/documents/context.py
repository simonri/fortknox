"""What a document builder knows besides the founder's answers (port of src/lib/formation/documents/context.ts): the date
it is printed, the date the founders signed the stiftelseurkund (the aktiebok and the first board decisions carry that
date), and, once Bolagsverket has registered the company, its organisation number, registered name and registration
date."""

from typing import NotRequired, TypedDict


class Registration(TypedDict):
  orgNumber: str
  name: str
  date: str


class DocumentContext(TypedDict):
  # ISO date (YYYY-MM-DD) the document is produced.
  today: str
  # ISO date the stiftelseurkund was signed, when known.
  deedDate: NotRequired[str | None]
  registration: NotRequired[Registration | None]
