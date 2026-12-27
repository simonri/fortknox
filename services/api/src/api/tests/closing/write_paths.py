"""Where Accounted's tables had no UPDATE or DELETE policy, a member's statement touched no row. Fortknox has no RLS (PLAN 4.1
step 4): what keeps those rows is that no code writes them."""

import re
from pathlib import Path
from typing import Literal

import api
from api.models.base import Model

_ROOT = Path(api.__file__).parent


def files_that(verb: Literal["update", "delete"], model: type[Model]) -> set[str]:
  """The app's files with an ORM or SQL statement of the kind against the model's table."""
  sql = {"update": "UPDATE", "delete": r"DELETE\s+FROM"}[verb]
  statement = re.compile(rf"\b{verb}\(\s*(models\.)?{model.__name__}\b|\b{sql}\s+(public\.)?{model.__tablename__}\b")
  sources = (path for path in _ROOT.rglob("*.py") if path.relative_to(_ROOT).parts[0] != "tests")
  return {str(path.relative_to(_ROOT)) for path in sources if statement.search(path.read_text())}
