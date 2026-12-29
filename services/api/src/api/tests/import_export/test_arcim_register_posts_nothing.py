"""Port of src/extensions/general/arcim-migration/__tests__/register-import-posts-nothing.test.ts: the register import
never posts. The verifikat of every migrated invoice is already in the books through SIE, so a posting path here would
book each document twice. The TS named three files; here every module of the package is read, so the ones later chunks
add are covered the day they land."""

import re
from pathlib import Path

import pytest
from api import migration_providers

PACKAGE = Path(migration_providers.__file__).parent
POSTING_PATHS = re.compile(
  r"api\.bookkeeping(\.engine| import [^\n]*\bengine\b)|\b\w*_entries import"
  + r"|\b(create_journal_entry|create_draft_entry|commit_entry|create_supplier_credit_note_entry|reverse_entry|correct_entry)\b"
)


@pytest.mark.parametrize("module", sorted(path.name for path in PACKAGE.glob("*.py")))
def test_reaches_no_posting_path(module: str) -> None:
  assert POSTING_PATHS.search((PACKAGE / module).read_text()) is None


def test_the_pattern_sees_a_posting_import() -> None:
  for line in ("from api.bookkeeping import engine", "from api.bookkeeping.engine import commit_entry", "await create_journal_entry(session)"):
    assert POSTING_PATHS.search(line)
