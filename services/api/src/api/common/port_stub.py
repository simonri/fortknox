"""Placeholders for code another module has not ported yet (docs/port/PLAN.md section 4.10).

A stub keeps the original signature and raises `PortStub("<ts file>:<export>")`. Its row in
docs/port/manifest/stubs/<needing module>.csv says who needs it; the owning module replaces the body with the real
port. Tests that need a stub's behavior carry `@pytest.mark.needs_stub("<stub>")` and are skipped until then.
"""


class PortStub(NotImplementedError):
  """Raised by a function whose owning module has not been ported yet."""

  def __init__(self, source: str) -> None:
    super().__init__(f"Not ported yet: {source}")
    self.source = source
