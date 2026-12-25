"""Who writes a table, read from the source: what stands in for Accounted's table grants, which Fortknox's one database
role does not have (PLAN 4.1 step 4)."""

import re
from pathlib import Path

API_ROOT = Path(__file__).resolve().parents[2]


def api_sources() -> dict[str, str]:
  """Every module of the API outside the tests, by its path."""
  paths = (path for path in API_ROOT.rglob("*.py") if "tests" not in path.relative_to(API_ROOT).parts)
  return {str(path.relative_to(API_ROOT)): path.read_text(encoding="utf-8") for path in paths}


def table_writers(table: str, model: str) -> set[tuple[str, str]]:
  """Every (module, statement) that writes the table, as SQL text, through supplier_invoices.rows or the ORM."""
  statement = re.compile(rf"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(?:public\.)?{table}\b", re.IGNORECASE)
  row_helper = re.compile(rf"\b(insert_rows|update_rows|delete_rows)\(\s*[\w.]+,\s*[\"']{table}[\"']")
  orm = re.compile(rf"\b(insert|update|delete)\(\s*{model}\b|(?<!class )\b({model})\(")
  found: set[tuple[str, str]] = set()
  for module, source in api_sources().items():
    found |= {(module, " ".join(match[1].upper().split())) for match in statement.finditer(source)}
    found |= {(module, match[1]) for match in row_helper.finditer(source)}
    found |= {(module, match[1] or "construct") for match in orm.finditer(source)}
  return found
