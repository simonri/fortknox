"""underlagKeyFor (api.transactions.underlag_key): what a stored read of a bank row is pinned to."""

from uuid import uuid4

from api.transactions.underlag_key import underlag_key_for


def test_is_the_document_the_row_pins_or_none() -> None:
  document = uuid4()
  assert underlag_key_for({"document_id": document}) == str(document)
  assert underlag_key_for({"document_id": None}) is None
  assert underlag_key_for({}) is None
