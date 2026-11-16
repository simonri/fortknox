"""extension_toggles' RLS policies (select/insert/update/delete: `auth.uid() = user_id`).

Accounted's application code never reads or writes extension_toggles (the per-company enable flags live in
extension_data); the table and its four policies are the 2024 per-user toggle table nothing uses since. Fortknox has
no RLS, so the policies hold when no code path can reach another user's rows. The only path is the account-erasure
cascade, which deletes the erased user's own rows (tests/integrity/test_pg_account_erasure.py). This pins that no
service, endpoint or worker touches the table, so a reader or writer added later has to bring its own user scoping
and a test for it.
"""

import ast
from pathlib import Path

import api
from api.models.integrations_core import ExtensionToggle

_API_ROOT = Path(api.__file__).parent
_ALLOWED = {
  _API_ROOT / "models" / "__init__.py",
  _API_ROOT / "models" / "integrations_core.py",
}


def _references(path: Path) -> bool:
  tree = ast.parse(path.read_text(), filename=str(path))
  for node in ast.walk(tree):
    if isinstance(node, ast.Name | ast.alias) and getattr(node, "id", getattr(node, "name", None)) == "ExtensionToggle":
      return True
    if isinstance(node, ast.Attribute) and node.attr == "ExtensionToggle":
      return True
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and "extension_toggles" in node.value:
      return True
  return False


def test_the_table_is_keyed_on_the_user() -> None:
  assert ExtensionToggle.__table__.c.user_id.nullable is False
  assert "company_id" not in ExtensionToggle.__table__.c


def test_no_code_outside_the_model_reads_or_writes_extension_toggles() -> None:
  offenders = [
    str(path.relative_to(_API_ROOT))
    for path in sorted(_API_ROOT.rglob("*.py"))
    if "tests" not in path.relative_to(_API_ROOT).parts and path not in _ALLOWED and _references(path)
  ]
  assert offenders == []
